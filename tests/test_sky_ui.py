"""Static contracts for the isolated, browser-only workspace."""
from html.parser import HTMLParser
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"
PAGE = (WEB / "index.html").read_text(encoding="utf8")
SKY = (WEB / "static" / "sky.js").read_text(encoding="utf8")


class Navigation(HTMLParser):
    def __init__(self):
        super().__init__()
        self.navs = []
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "nav":
            self.navs.append([])
        if tag == "button" and "data-view" in a:
            self.navs[-1].append(a["data-view"])
        if "id" in a:
            assert a["id"] not in self.ids
            self.ids.add(a["id"])


def test_sky_navigation_and_boot_order():
    dom = Navigation()
    dom.feed(PAGE)
    assert dom.navs[:2] == [["workbench", "glossary", "settings"], ["prompt", "guide", "faq"]]
    assert {"general-tab", "new-task-dialog", "risk-list", "review-task-select", "batch-bar", "bulk-recommended",
            "url-video-context", "url-job-glossary", "upload-video-context", "upload-job-glossary", "finish-cover"} <= dom.ids
    assert PAGE.index("workbench-core.js?") < PAGE.index("sky.js?") < PAGE.index("app.js?")
    assert "sky.css?v=20270101-sky4" in PAGE
    assert 'class="focus-bar"' in PAGE
    assert PAGE.index('id="bulk-recommended"') > PAGE.index('class="focus-bar"')
    assert 'class="legacy-hidden" hidden' in PAGE
    assert 'class="task-hints-disclosure"' in PAGE


def test_sky_browser_only_upload_and_hotkeys():
    for value in ("indexedDB.open", "createImageBitmap", "URL.revokeObjectURL", "event.clipboardData",
                  "e.dataTransfer.files", "ctrlKey||e.metaKey", "key-sheet", "spot-query"):
        assert value in SKY
    image_code = SKY[SKY.index("function asset("):SKY.index("function ingest(")]
    assert "api(" not in image_code and "fetch(" not in image_code
    assert "localStorage.setItem(storeKey,JSON.stringify(settings))" in image_code
    assert 'id="wall-file"' in PAGE and 'id="face-file"' in PAGE


def test_sky_review_and_delivery_are_bound_to_existing_actions():
    assert "payload" in SKY and "method:'PATCH'" in SKY
    assert "review_pending_count===0" in SKY and "burn_review_ready===true" in SKY
    assert "openDownloadsFolder" in SKY and "openCapcutApp" in SKY and "requestBurnedVideo" in SKY
    assert "editor.dispatchEvent(new Event('input'" in SKY
    assert "textContent=previewText(editor.value)" in SKY
    assert "navigator.clipboard.writeText(citation(" in SKY
    assert "api('/api/glossary',{method:'POST'" in SKY
    assert "parseTermOverrides" in SKY and "coverArtifactKey" in SKY and "entityGroupChips" in SKY
    assert "entity-group-chip" in SKY and "finish-cover" in SKY


def test_sky_desktop_and_accessible_motion():
    css = (WEB / "static" / "sky.css").read_text(encoding="utf8")
    for value in ("prefers-reduced-motion:reduce", "scale(.97)", "aspect-ratio:16/9",
                  "340px minmax(0,1fr)", "color-scheme:dark", ":focus-visible"):
        assert value in css
    for theme in ("day", "stars", "phoebe", "plain"):
        assert f'data-theme="{theme}"' in PAGE


def test_dark_task_overview_uses_glass_palette():
    css = (WEB / "static" / "sky.css").read_text(encoding="utf8")
    selector = "body[data-glass=dark] #detail #detail-panel-overview"
    assert "body[data-glass=dark] #jobs-list .job-error-banner" in css
    assert selector in css
    block = css.split(selector, 1)[1].split("}", 1)[0]
    assert "color:var(--text)" in block
    for item in (".workflow-step", ".overview-phoebe-status", ".overview-download"):
        assert item in css.split(selector, 1)[1]
