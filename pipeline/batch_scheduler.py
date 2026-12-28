"""Bounded Round 1 scheduling; no prompts or source text in queue metrics."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import threading
import time


def reusable_results(results, batch, *, complete=False):
    """Validate cached results against the current exact ID/source binding.

    Ambiguous duplicates are excluded even from partial reuse. A completed
    callback must have exactly one nonempty translation per current source ID.
    """
    expected = {sub.id: sub.text for sub in batch}
    valid, seen, ambiguous = {}, set(), set()
    for item in results or []:
        if not isinstance(item, dict):
            continue
        ident = item.get("id")
        if not isinstance(ident, int) or isinstance(ident, bool):
            continue
        if ident in seen:
            ambiguous.add(ident)
        seen.add(ident)
        if (ident in expected and item.get("original") == expected[ident]
                and isinstance(item.get("translated"), str)
                and item["translated"].strip()):
            # Only fields accepted by TranslateResult cross the cache boundary.
            valid[ident] = {key: value for key, value in item.items() if key in {
                "id", "original", "translated", "tokens_in", "tokens_out", "cost", "cached",
            }}
    for ident in ambiguous:
        valid.pop(ident, None)
    if complete and (set(valid) != set(expected) or len(results or []) != len(expected)):
        return None
    return [valid[sub.id] for sub in batch if sub.id in valid]


def run_dynamic_batches(items, worker, on_result, *, max_workers,
                        check_cancel, metrics, priority=None):
    """Dispatch at most max_workers, replenish only after terminal results.

    Any exception from a worker, cancellation check or callback stops dispatch.
    Active workers finish their existing work before the exception propagates.
    Workers return ordinary per-batch failures as values to keep replenishing.
    """
    if not isinstance(max_workers, int) or isinstance(max_workers, bool) or not 1 <= max_workers <= 8:
        raise ValueError("translation_parallelism must be an integer from 1 to 8")
    started = time.monotonic()
    ordered = list(enumerate(items))
    if priority is not None and max_workers > 1:
        ordered.sort(key=lambda pair: (-priority(pair[1]), pair[0]))
    pending = iter(ordered)
    stop = threading.Event()
    lock = threading.Lock()
    metrics.update({"parallelism": max_workers, "submitted": 0, "completed": 0,
                    "inflight": 0, "peak_inflight": 0, "wait_seconds": 0.0,
                    "queue_wait_seconds": 0.0, "elapsed_seconds": 0.0})

    def invoke(index, data):
        with lock:
            metrics["queue_wait_seconds"] += time.monotonic() - started
        try:
            check_cancel()
            return worker(index, data)
        except BaseException:
            stop.set()
            raise

    pool = ThreadPoolExecutor(max_workers=max_workers)
    active = {}
    try:
        while True:
            check_cancel()
            if not stop.is_set():
                while len(active) < max_workers:
                    check_cancel()
                    if stop.is_set():
                        break
                    pair = next(pending, None)
                    if pair is None:
                        break
                    index, data = pair
                    active[pool.submit(invoke, index, data)] = index
                    metrics["submitted"] += 1
                    metrics["inflight"] = len(active)
                    metrics["peak_inflight"] = max(metrics["peak_inflight"], len(active))
            if not active:
                break
            wait_started = time.monotonic()
            done, _ = wait(active, timeout=0.05, return_when=FIRST_COMPLETED)
            metrics["wait_seconds"] += time.monotonic() - wait_started
            # Resolve all currently finished futures before replenishing; a
            # concurrently completed fatal failure must stop new submissions.
            done |= {future for future in active if future.done()}
            resolved = [(future, future.result()) for future in done]
            check_cancel()
            for future, result in resolved:
                del active[future]
                metrics["completed"] += 1
                metrics["inflight"] = len(active)
                on_result(result)
    finally:
        stop.set()
        for future in active:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        metrics["inflight"] = 0
        metrics["elapsed_seconds"] = round(time.monotonic() - started, 3)
        for key in ("wait_seconds", "queue_wait_seconds"):
            metrics[key] = round(metrics[key], 3)
