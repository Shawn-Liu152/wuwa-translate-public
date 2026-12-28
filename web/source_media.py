"""Independent source-media export: failure never resets completed translation."""
import threading
import uuid
import hashlib
from pathlib import Path
from pipeline.pipeline_manifest import PipelineCancelled
from pipeline.safe_errors import public_error_fields, safe_public_text
from pipeline.video_range import normalize_range
from web.job_storage import now
from web.runtime_budget import DiskBudgetGuard
from web.storage_preflight import check_storage
from web.performance_trace_q17 import stage_span


def _source_cookie_generation(token):
    return -int(hashlib.sha256(str(token).encode('utf-8')).hexdigest(),16)-1


class SourceMediaMixin:
    def _media_export_update(self, job_id, token, **changes):
        with self.lock:
            job=self._load(job_id)
            export=job.setdefault('exports',{}).setdefault('source_video',{})
            if export.get('token')!=token:return None
            export.update(changes,updated_at=now())
            job['updated_at']=now();self._save(job)
            return job

    def request_source_video(self,job_id, *, youtube_auth=None, youtube_cookie=None):
        with self.lock:
            self._require_accepting_work();job=self._load(job_id)
            if not job.get('url'):raise ValueError('只有URL任务可以下载源视频')
            if job.get('status') in {'paused','cancelled'}:raise ValueError('请先继续任务再下载视频')
            if youtube_auth is not None and youtube_auth not in {'none','chrome','file'}:
                raise ValueError('无效的 YouTube 认证方式')
            auth=youtube_auth if youtube_auth is not None else (job.get('options') or {}).get('youtube_auth','none')
            if auth=='file' and not youtube_cookie:
                raise ValueError('请重新提供 cookies.txt 内容后仅重试视频')
            if auth!='file' and youtube_cookie:
                raise ValueError('粘贴 Cookie 时认证方式必须选择 cookies.txt')
            future=self.media_futures.get(job_id)
            if future is not None and not future.done():
                old_cancel=self.media_cancel_events.get(job_id)
                export=(job.get('exports') or {}).get('source_video') or {}
                if not (old_cancel and old_cancel.is_set() and export.get('status')=='cancelled'):
                    if youtube_auth is not None:
                        raise ValueError('请先停止当前视频下载，再更新认证')
                    return self._with_summary(job)
                future.cancel()
            video=(job.get('artifacts') or {}).get('video')
            if video and self._safe_job_path(job_id,video).is_file():return self._with_summary(job)
            if (job.get('artifacts') or {}).get('prepared_video'):
                try:
                    self._burn_media_spec(job)
                    return self._with_summary(job)
                except (OSError, ValueError):
                    pass  # Retry into a new owned source, preserving old evidence.
            token=uuid.uuid4().hex
            # A negative token-derived generation keeps media credentials apart
            # from the subtitle/download generation without changing either.
            credential_generation=_source_cookie_generation(token)
            if auth=='file':
                self.private_cookie_store.queue(job_id,credential_generation,youtube_cookie)
            if youtube_auth is not None:
                job.setdefault('options',{})['youtube_auth']=auth
            job.setdefault('exports',{})['source_video']={'status':'queued','token':token,'progress':0,
                'error_code':None,'message':'字幕准备与视频下载独立进行','updated_at':now()}
            cancel=threading.Event()
            self.media_cancel_events[job_id]=cancel
            try:
                self._save(job)
                new_future=self.media_pool.submit(self._run_source_video,job_id,token,cancel)
                self.media_futures[job_id]=new_future
                new_future.add_done_callback(lambda _:self.private_cookie_store.discard(job_id,credential_generation))
            except BaseException:
                cancel.set()
                self.private_cookie_store.discard(job_id,credential_generation)
                self._media_export_update(job_id,token,status='failed',error_code='interrupted',
                    message=public_error_fields('interrupted')['message'])
                raise
            return self._with_summary(job)

    def cancel_source_video(self,job_id):
        with self.lock:
            event=self.media_cancel_events.get(job_id)
            if event:event.set()
            job=self._load(job_id);export=(job.get('exports') or {}).get('source_video') or {}
            if export.get('status') in {'queued','running'}:
                if export.get('token'):
                    self.private_cookie_store.discard(job_id,_source_cookie_generation(export['token']))
                export.update(status='cancelled',message='视频下载已停止，字幕进度保留',updated_at=now())
                self._save(job)
            return self._with_summary(job)

    def _run_source_video(self,job_id,token,cancel=None):
        from web.downloads import run_download
        from web.worker_runtime import WorkerRuntime
        runtime = WorkerRuntime(self, job_id, self._load(job_id).get('generation', 0),
                                'source_video', token=token).start()
        cancel=cancel if cancel is not None else self.media_cancel_events[job_id]
        private_cookie_path=None
        credential_generation=_source_cookie_generation(token)
        guard=DiskBudgetGuard(self._disk_usage,self._runtime_disk_limit(),cancel.set,
            free_bytes=self._runtime_disk_free,on_disk_limit=cancel.set)
        acquired=False
        def stopped():
            if cancel.is_set() or guard.exceeded.is_set():return True
            with self.lock:
                job=self._load(job_id)
                return not self._accepting_work or job.get('status') in {'paused','cancelled'} or ((job.get('exports') or {}).get('source_video') or {}).get('token')!=token
        def space(estimate):
            guard.checkpoint()
            return check_storage(estimate,self._workspace(job_id),task_usage_bytes=self._disk_usage(),task_limit_bytes=self._runtime_disk_limit())
        def progress(message):
            if not stopped():self._media_export_update(job_id,token,status='running',message=safe_public_text(message))
        guard.thread.start()
        try:
            with stage_span(self,job_id,runtime.generation,'source_wait',token=token):
                while not self._media_io_lock.acquire(timeout=.25):
                    guard.checkpoint()
                    if stopped():raise PipelineCancelled('Media download stopped')
                acquired=True
                if stopped():raise PipelineCancelled('Media download stopped')
            job=self._load(job_id);options=job.get('options') or {}
            from web.prepared_media import preparation_allowed
            self._media_export_update(job_id,token,status='running')
            if options.get('youtube_auth')=='file':
                private_cookie_path=self.private_cookie_store.materialize(job_id,credential_generation)
            with stage_span(self,job_id,runtime.generation,'source_download',token=token):
                assets=run_download(job['url'],str(self._workspace(job_id)),proxy=options.get('proxy',''),
                    download_video=True,download_subtitles=False,download_thumbnail=False,
                    video_quality=options.get('video_quality','1080'),source_language=options.get('source_language','en'),
                    clip_options=normalize_range(options),probe_storage_metadata=True,
                    fragment_concurrency=options.get('fragment_concurrency',3),
                    cookies_from_browser='chrome' if options.get('youtube_auth')=='chrome' else '',
                    cookies_file=str(private_cookie_path) if private_cookie_path else '',
                    emit=progress,cancel_check=stopped,storage_check=space,
                    **({'prepare_for_burn': True} if preparation_allowed(options) else {}))
            guard.checkpoint()
            with self.lock:
                if stopped():raise PipelineCancelled('Media download stopped')
                current=self._load(job_id)
                current.setdefault('artifacts',{}).update(assets)
                if assets.get('video'):
                    current.setdefault('inputs',{})['video']=assets['video']
                current['exports']['source_video'].update(status='completed',progress=100,
                    message='成片素材已准备好，审校后一次生成带字幕视频' if assets.get('prepared_video') else '所选视频已准备好',updated_at=now())
                if current.get('status')=='completed':
                    current=self._organize_technical_files(current)['job']
                self._save(current)
            self._defer_or_start_requested_burn(job_id)
        except Exception as error:
            code=guard.reason or ('cancelled' if isinstance(error,PipelineCancelled) else getattr(error,'error_code','download_error'))
            fields=public_error_fields(code)
            self._media_export_update(job_id,token,status='cancelled' if code=='cancelled' else 'failed',
                error_code=code,message=safe_public_text(str(error)) if code=='download_error' else fields['message'])
        finally:
            self.private_cookie_store.discard(job_id,credential_generation)
            self.private_cookie_store.cleanup_materialized(private_cookie_path)
            if acquired:self._media_io_lock.release()
            guard.finish()
            runtime.finish('cancelled' if cancel.is_set() else 'finished')
