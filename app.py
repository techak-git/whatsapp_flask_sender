import os, json, time, uuid, threading, datetime, shutil
from flask import Flask, request, redirect, url_for, session, render_template_string, send_file, jsonify
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# =========================================================
# CONFIG
# =========================================================
APP_SECRET = os.environ.get("APP_SECRET", "change-me-now")
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
SESSIONS_DIR = os.path.join(BASE_DIR, "sessions")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(SESSIONS_DIR, exist_ok=True)

USERS_FILE = os.path.join(DATA_DIR, "users.json")
JOBS_FILE = os.path.join(DATA_DIR, "jobs.json")
LOCK_FILE = os.path.join(DATA_DIR, "jobs.lock")

# WhatsApp selectors (these break sometimes if WA updates UI)
SEL_CHAT_LIST = "div[aria-label='Chat list']"
SEL_CLIP = "span[data-icon='clip']"
SEL_SEND = "span[data-icon='send']"
SEL_FILE_INPUT = "input[type='file']"
WHATSAPP_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"

# =========================================================
# Flask App
# =========================================================
app = Flask(__name__)
app.secret_key = APP_SECRET

# =========================================================
# Simple file lock (good enough for MVP on single server)
# =========================================================
_lock_mutex = threading.Lock()

def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except:
        return default

def save_json(path, data):
    # Use unique temp file + replace retries for Windows file lock races.
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())

    for i in range(8):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 7:
                raise
            time.sleep(0.08 * (i + 1))
        except FileNotFoundError:
            # Temp file already moved or removed.
            return
    if os.path.exists(tmp):
        try:
            os.remove(tmp)
        except:
            pass

def _safe_query_selector(page, selector, retries=3, delay_ms=220):
    for _ in range(retries):
        try:
            return page.query_selector(selector)
        except Exception as e:
            msg = str(e)
            if "Execution context was destroyed" in msg or "Cannot find context" in msg:
                page.wait_for_timeout(delay_ms)
                continue
            raise
    return None

def _safe_wait_for_function(page, expr, timeout=12000, retries=3, delay_ms=250):
    for _ in range(retries):
        try:
            return page.wait_for_function(expr, timeout=timeout)
        except Exception as e:
            msg = str(e)
            if "Execution context was destroyed" in msg or "Cannot find context" in msg:
                page.wait_for_timeout(delay_ms)
                continue
            raise
    raise Exception("Timed out waiting for browser function after navigation retries.")

def _safe_goto(page, url, attempts=3, timeout=90000):
    last_err = None
    for i in range(attempts):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return
        except PlaywrightTimeoutError as e:
            last_err = e
            if i == attempts - 1:
                raise
            page.wait_for_timeout(1200 * (i + 1))
    if last_err:
        raise last_err

def _wait_for_attach_ready(page, timeout_ms=90000):
    attach_selector = "div[aria-label='Attach'], button[aria-label='Attach'], button[title='Attach'], [data-testid='attach-menu-plus'], span[data-icon='plus'], span[data-icon='clip']"
    start = time.time()
    while (time.time() - start) * 1000 < timeout_ms:
        if _safe_query_selector(page, attach_selector):
            return True
        if _safe_query_selector(page, "text=Phone number shared via url is invalid"):
            raise Exception("Invalid phone number or not on WhatsApp.")
        if _safe_query_selector(page, "text=Use WhatsApp on your phone to get started"):
            raise Exception("WhatsApp session expired. Reconnect required.")
        if _safe_query_selector(page, "text=Steps to log in") or \
           _safe_query_selector(page, "text=Log in with phone number") or \
           _safe_query_selector(page, "canvas[aria-label*='Scan']") or \
           _safe_query_selector(page, "[data-testid='qrcode'] canvas"):
            raise Exception("WhatsApp session expired. Reconnect from /connect.")
        # WhatsApp may show "Starting chat" overlay for several seconds.
        if _safe_query_selector(page, "text=Starting chat"):
            page.wait_for_timeout(700)
            continue
        page.wait_for_timeout(300)
    return False

def _get_chat_header_info(page):
    try:
        return page.evaluate("""
        () => {
          const titleEl = document.querySelector('header span[title], header h1, header div[dir="auto"]');
          const subtitleEls = Array.from(document.querySelectorAll('header span, header div'));
          let subtitle = "";
          for (const el of subtitleEls) {
            const t = (el.textContent || "").trim();
            if (!t) continue;
            if (t.toLowerCase().includes("message yourself")) {
              subtitle = t;
              break;
            }
          }
          return {
            title: titleEl ? (titleEl.getAttribute('title') || titleEl.textContent || '').trim() : '',
            subtitle
          };
        }
        """)
    except Exception:
        return {"title": "", "subtitle": ""}

def with_jobs_lock(fn):
    # prevents concurrent read/write corruption
    with _lock_mutex:
        return fn()

def get_users():
    return load_json(USERS_FILE, [])

def save_users(users):
    save_json(USERS_FILE, users)

def get_jobs():
    return load_json(JOBS_FILE, [])

def save_jobs(jobs):
    save_json(JOBS_FILE, jobs)

def get_user():
    uid = session.get("user_id")
    if not uid:
        return None
    users = get_users()
    for u in users:
        if u["id"] == uid:
            return u
    return None

def session_path(user_id):
    return os.path.join(SESSIONS_DIR, f"{user_id}.json")

def qr_path(user_id):
    return os.path.join(SESSIONS_DIR, f"{user_id}.qr.png")

def browser_dir(user_id):
    # persistent profile per user (best way to keep WA session stable)
    d = os.path.join(SESSIONS_DIR, f"{user_id}.profile")
    os.makedirs(d, exist_ok=True)
    return d

# =========================================================
# WhatsApp Session Manager (per user)
# =========================================================
SESSION_STATE = {}
SESSION_MUTEX = threading.Lock()

"""
SESSION_STATE[user_id] = {
  "status": "idle|starting|waiting_qr|connected|failed",
  "message": "...",
  "updated_at": "...",
}
"""

def set_state(user_id, status, message=""):
    with SESSION_MUTEX:
        SESSION_STATE[user_id] = {
            "status": status,
            "message": message,
            "updated_at": _now()
        }

def get_state(user_id):
    with SESSION_MUTEX:
        return SESSION_STATE.get(user_id, {"status": "idle", "message": "", "updated_at": _now()})

def is_connected(user_id):
    # Marker file is written when profile session is confirmed connected.
    return os.path.exists(session_path(user_id))

def clear_user_session(user_id):
    removed = False
    for p in (session_path(user_id), qr_path(user_id)):
        try:
            if os.path.exists(p):
                os.remove(p)
                removed = True
        except:
            pass
    try:
        pdir = browser_dir(user_id)
        if os.path.exists(pdir):
            shutil.rmtree(pdir, ignore_errors=True)
            removed = True
    except:
        pass
    return removed

def launch_browser_with_fallback(playwright, headless=True, allow_chromium_fallback=False):
    """
    Prefer system Chrome/Edge (newer, WhatsApp-compatible), fallback to bundled Chromium.
    Returns: (browser, browser_name)
    """
    attempts = [
        ("chrome", {"channel": "chrome"}),
        ("msedge", {"channel": "msedge"}),
    ]
    if allow_chromium_fallback:
        attempts.append(("chromium", {}))
    last_err = None
    for name, opts in attempts:
        try:
            browser = playwright.chromium.launch(
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"],
                **opts
            )
            return browser, name
        except Exception as e:
            last_err = e
    raise last_err

def launch_persistent_context_with_fallback(playwright, user_data_dir, headless=True, allow_chromium_fallback=False):
    attempts = [
        ("chrome", {"channel": "chrome"}),
        ("msedge", {"channel": "msedge"}),
    ]
    if allow_chromium_fallback:
        attempts.append(("chromium", {}))

    last_err = None
    for name, opts in attempts:
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"],
                viewport={"width": 1366, "height": 768},
                user_agent=WHATSAPP_UA,
                locale="en-US",
                **opts
            )
            return context, name
        except Exception as e:
            last_err = e
    raise last_err

def _connect_worker(user_id):
    """
    Opens WhatsApp Web and generates QR screenshot.
    Once logged in, saves a local connected marker.
    """
    try:
        set_state(user_id, "starting", "Launching browser...")
        # remove stale QR image from prior attempts
        try:
            old_qr = qr_path(user_id)
            if os.path.exists(old_qr):
                os.remove(old_qr)
        except:
            pass

        with sync_playwright() as p:
            context, browser_name = launch_persistent_context_with_fallback(
                p,
                browser_dir(user_id),
                headless=True,
                allow_chromium_fallback=False
            )
            page = context.pages[0] if context.pages else context.new_page()

            set_state(user_id, "waiting_qr", f"Loading WhatsApp Web in {browser_name}...")
            page.goto("https://web.whatsapp.com", wait_until="domcontentloaded")

            # wait for QR OR chat list
            # if already logged in, chat list appears quickly
            qr_saved = False
            qr_selectors = [
                "canvas[aria-label*='Scan']",
                "[data-testid='qrcode'] canvas",
                "div[data-ref] canvas",
                "canvas"
            ]

            for i in range(90):
                unsupported = page.query_selector("text=WhatsApp works with Google Chrome")
                if unsupported:
                    page.screenshot(path=qr_path(user_id), full_page=True)
                    set_state(user_id, "failed", "Unsupported browser detected by WhatsApp. Install/update Chrome or Edge, then retry.")
                    context.close()
                    return

                if page.query_selector(SEL_CHAT_LIST):
                    # logged in
                    save_json(session_path(user_id), {"connected_at": _now(), "profile_dir": browser_dir(user_id)})
                    set_state(user_id, "connected", "Already connected.")
                    context.close()
                    return

                # try find QR element
                qr = None
                for sel in qr_selectors:
                    candidate = page.query_selector(sel)
                    if not candidate:
                        continue
                    # avoid tiny/irrelevant canvases
                    box = candidate.bounding_box()
                    if box and box["width"] >= 120 and box["height"] >= 120:
                        qr = candidate
                        break

                if qr:
                    qr.screenshot(path=qr_path(user_id))
                    set_state(user_id, "waiting_qr", "Scan QR from your phone.")
                    qr_saved = True
                    break

                if i % 10 == 0:
                    set_state(user_id, "waiting_qr", "Loading WhatsApp Web... searching for QR.")
                time.sleep(1)

            if not qr_saved:
                # fallback: save full page so UI can show what browser sees
                page.screenshot(path=qr_path(user_id), full_page=True)
                set_state(user_id, "failed", "QR not detected. Check /qr.png for browser screenshot.")
                context.close()
                return

            # now wait for login completion (up to 2 minutes)
            page.wait_for_selector(SEL_CHAT_LIST, timeout=120000)

            save_json(session_path(user_id), {"connected_at": _now(), "profile_dir": browser_dir(user_id)})
            set_state(user_id, "connected", "WhatsApp connected successfully.")
            context.close()

    except Exception as e:
        set_state(user_id, "failed", f"Connect failed: {str(e)}")

def start_connect(user_id):
    # avoid starting multiple threads
    state = get_state(user_id)
    if state["status"] in ("starting", "waiting_qr"):
        return

    t = threading.Thread(target=_connect_worker, args=(user_id,), daemon=True)
    t.start()

# =========================================================
# WhatsApp Sender (Playwright)
# =========================================================
def wa_send_image(user_id, number, image_path, caption):
    with sync_playwright() as p:
        context, _ = launch_persistent_context_with_fallback(
            p,
            browser_dir(user_id),
            headless=True,
            allow_chromium_fallback=False
        )
        page = context.new_page()
        try:
            _safe_goto(page, "https://web.whatsapp.com")
            page.wait_for_timeout(1000)
            # Detect expired/invalid session before opening chat URL.
            for _ in range(20):
                if _safe_query_selector(page, SEL_CHAT_LIST):
                    break
                if _safe_query_selector(page, "text=Steps to log in") or \
                   _safe_query_selector(page, "text=Log in with phone number") or \
                   _safe_query_selector(page, "canvas[aria-label*='Scan']") or \
                   _safe_query_selector(page, "[data-testid='qrcode'] canvas"):
                    raise Exception("WhatsApp session expired. Reconnect from /connect.")
                page.wait_for_timeout(250)

            # open chat by URL (do not prefill message text; caption is set in media composer)
            url = f"https://web.whatsapp.com/send?phone={number}"
            _safe_goto(page, url)
            page.wait_for_timeout(1500)

            ui_ready = _wait_for_attach_ready(page, timeout_ms=90000)
            if not ui_ready:
                # One refresh attempt for transient chat init stalls.
                _safe_goto(page, url)
                page.wait_for_timeout(1200)
                ui_ready = _wait_for_attach_ready(page, timeout_ms=45000)

            if not ui_ready:
                raise Exception("Chat UI not ready. Could not find attachment controls.")

            # Guard: if WA opened "Message yourself", this send would go to wrong chat.
            header = _get_chat_header_info(page)
            if "message yourself" in (header.get("subtitle", "").lower()):
                raise Exception(f"Wrong chat opened for {number}: '{header.get('title', '')}' ({header.get('subtitle', '')}).")

            # Extension-style attach click
            clicked_attach = page.evaluate("""
            () => {
              const attach = document.querySelector('div[aria-label="Attach"]')
                || document.querySelector('button[aria-label="Attach"]')
                || document.querySelector('button[title="Attach"]')
                || document.querySelector('span[data-icon="plus"]')
                || document.querySelector('span[data-icon="clip"]');
              if (!attach) return false;
              const clickable = attach.closest('button, div[role="button"]') || attach;
              clickable.click();
              return true;
            }
            """)
            if not clicked_attach:
                raise Exception("Attach button not found.")

            page.wait_for_timeout(500)

            # Extension-style upload strategy:
            # 1) try filechooser event by clicking Photos & videos text/menu items
            # 2) fallback to direct input[type=file] selection with extension-like heuristics
            uploaded = False
            input_accepts = []
            try:
                with page.expect_file_chooser(timeout=1800) as fc:
                    page.evaluate("""
                    () => {
                      // Method 1: span text contains photos+video
                      const spans = Array.from(document.querySelectorAll('span'));
                      for (const span of spans) {
                        const text = (span.textContent || '').trim().toLowerCase();
                        if (text.includes('photos') && text.includes('video')) {
                          const clickable = span.closest('div[role="button"], li, div[tabindex], div[tabindex="-1"]') || span.parentElement;
                          if (clickable) { clickable.click(); return true; }
                        }
                      }
                      // Method 2: menu items with photo/video text
                      const items = Array.from(document.querySelectorAll('div[tabindex="-1"], li'));
                      for (const item of items) {
                        const text = (item.textContent || '').trim().toLowerCase();
                        if (text.includes('photos') || (text.includes('photo') && text.includes('video'))) {
                          item.click();
                          return true;
                        }
                      }
                      return false;
                    }
                    """)
                chooser = fc.value
                chooser.set_files(image_path)
                uploaded = True
            except PlaywrightTimeoutError:
                uploaded = False

            if not uploaded:
                page.wait_for_timeout(500)
                _safe_wait_for_function(page, "() => document.querySelectorAll('input[type=\"file\"]').length > 0", timeout=7000)

                inputs = page.query_selector_all("input[type='file']")
                file_input = None
                for inp in inputs:
                    accept = (inp.get_attribute("accept") or "").lower()
                    input_accepts.append(accept or "none")
                    if "image/" in accept and "video/" in accept:
                        file_input = inp
                        break
                if not file_input:
                    file_input = page.query_selector("input[accept='image/*,video/*']")
                if not file_input:
                    for inp in inputs:
                        accept = (inp.get_attribute("accept") or "").lower()
                        if accept in ("image/webp", "image/*"):
                            continue
                        file_input = inp
                        break
                if not file_input and inputs:
                    file_input = inputs[-1]
                if not file_input:
                    accepts_text = ", ".join(input_accepts[:8]) if input_accepts else "no inputs"
                    raise Exception(f"Photos/Videos file input not found. Accepts seen: {accepts_text}")

                file_input.set_input_files(image_path)
            page.wait_for_timeout(700)

            # wait for media preview send button
            page.wait_for_selector("div[aria-label='Send'], button[aria-label='Send'], span[data-icon='wds-ic-send-filled'], span[data-icon='send']", timeout=12000)

            # ensure we are in media composer (not plain chat composer)
            media_mode = page.evaluate("""
            () => {
              const indicators = [
                'div[aria-label="Close"]',
                'div[aria-label="Remove attachment"]',
                'div[aria-label="Crop and rotate"]',
                'div[aria-label="Paint"]'
              ];
              return indicators.some(sel => !!document.querySelector(sel));
            }
            """)
            if not media_mode:
                raise Exception("Image was not attached (media preview not opened).")

            # Extension behavior: if opened in sticker mode, do not send.
            is_sticker_mode = page.evaluate("""
            () => {
              const hasStickerTools = !!(
                document.querySelector('div[aria-label="Crop and rotate"]')
                || document.querySelector('div[aria-label="Paint"]')
              );
              const editables = Array.from(document.querySelectorAll('div[contenteditable="true"]'));
              let captionInput = null;
              for (const el of editables) {
                if (el.getAttribute('data-tab') === '10') continue;
                const rect = el.getBoundingClientRect();
                if (rect.width > 50 && rect.height > 10) {
                  captionInput = el;
                  break;
                }
              }
              return hasStickerTools && !captionInput;
            }
            """)
            if is_sticker_mode:
                page.evaluate("""
                () => {
                  const closeBtn = document.querySelector('div[aria-label="Close"]')
                    || document.querySelector('div[aria-label="Remove attachment"]')
                    || document.querySelector('span[data-icon="x-alt"]')?.closest('div[role="button"]');
                  if (closeBtn) closeBtn.click();
                  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
                }
                """)
                raise Exception("Image opened as sticker (wrong upload input selected).")

            # add caption in media composer (if caption field exists)
            if caption:
                page.evaluate("""
                (text) => {
                  const editables = Array.from(document.querySelectorAll('div[contenteditable="true"]'));
                  for (const el of editables) {
                    if (el.getAttribute('data-tab') === '10') continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width > 50 && rect.height > 10) {
                      el.focus();
                      el.innerHTML = '';
                      document.execCommand('insertText', false, text);
                      el.dispatchEvent(new InputEvent('input', { bubbles: true }));
                      break;
                    }
                  }
                }
                """, caption)

            # Baseline before send click: success must be tied to a newly created outgoing row.
            baseline = page.evaluate("""
            () => {
              const rows = Array.from(document.querySelectorAll('div.message-out'));
              const ids = [];
              for (const row of rows) {
                const idNode = row.querySelector('[data-id]');
                const idVal = idNode ? idNode.getAttribute('data-id') : null;
                if (idVal) ids.push(idVal);
              }
              return { outCount: rows.length, ids };
            }
            """)

            sent = page.evaluate("""
            () => {
              const send = document.querySelector('div[aria-label="Send"][role="button"]')
                || document.querySelector('button[aria-label="Send"]')
                || document.querySelector('span[data-icon="wds-ic-send-filled"]')?.closest('div[role="button"]')
                || document.querySelector('span[data-icon="send"]')?.closest('button, div[role="button"]');
              if (!send) return false;
              send.click();
              return true;
            }
            """)
            if not sent:
                raise Exception("Send button not found after upload.")

            page.wait_for_timeout(500)
            # if composer still open, retry one more click
            page.evaluate("""
            () => {
              const stillOpen = document.querySelector('div[aria-label="Send"][role="button"]');
              if (stillOpen) stillOpen.click();
            }
            """)
            page.wait_for_timeout(700)

            # Verify send completion: wait for message status on newest outgoing bubble
            # before closing the browser context.
            try:
                page.wait_for_function("""
                () => {
                  const mediaComposerOpen = !!(
                    document.querySelector('div[aria-label="Send"][role="button"]')
                    || document.querySelector('button[aria-label="Send"]')
                    || document.querySelector('span[data-icon="wds-ic-send-filled"]')
                  );
                  return !mediaComposerOpen;
                }
                """, timeout=20000)

                status = "none"
                for _ in range(75):  # up to ~45 seconds
                    status = page.evaluate("""
                    (b) => {
                      const rows = Array.from(document.querySelectorAll('div.message-out'));
                      if (!rows.length) return "none";

                      const baselineIds = new Set((b.ids || []).filter(Boolean));
                      const baselineCount = Number.isFinite(b.outCount) ? b.outCount : 0;

                      // Pick newest row that is NEW compared to baseline by id or appended count.
                      let candidate = null;
                      for (let i = rows.length - 1; i >= 0; i--) {
                        const row = rows[i];
                        const idNode = row.querySelector('[data-id]');
                        const idVal = idNode ? idNode.getAttribute('data-id') : null;
                        const isNewById = !!(idVal && !baselineIds.has(idVal));
                        const isNewByCount = rows.length > baselineCount && i >= baselineCount;
                        if (isNewById || isNewByCount) {
                          candidate = row;
                          break;
                        }
                      }

                      if (!candidate) return "waiting_new";
                      if (candidate.querySelector('span[data-icon="msg-error"], [aria-label*="Retry"], [title*="Retry"]')) return "error";
                      if (candidate.querySelector('span[data-icon="msg-dblcheck"], span[data-icon="status-dblcheck"], span[data-icon="msg-check"], span[data-icon="msg-time"]')) return "ok";
                      return "pending";
                    }
                    """, baseline)
                    if status == "ok":
                        break
                    if status == "error":
                        raise Exception("Message failed to send (WhatsApp showed retry/error icon).")
                    page.wait_for_timeout(600)

                if status != "ok":
                    raise Exception("Send clicked, but final message status was not observed.")

                # Final guard before success logging.
                header2 = _get_chat_header_info(page)
                if "message yourself" in (header2.get("subtitle", "").lower()):
                    raise Exception(f"Send landed in wrong chat for {number}: '{header2.get('title', '')}' ({header2.get('subtitle', '')}).")
            except Exception as e:
                raise Exception(f"Send click happened, but send completion was not confirmed. Detail: {str(e)}")
        except Exception as e:
            debug_path = os.path.join(SESSIONS_DIR, f"send_debug_{int(time.time())}.png")
            try:
                page.screenshot(path=debug_path, full_page=True)
                raise Exception(f"{str(e)} (debug screenshot: {os.path.basename(debug_path)})")
            except:
                raise
        finally:
            try:
                context.close()
            except:
                pass

# =========================================================
# Background Worker Loop
# =========================================================
WORKER_RUNNING = True
WORKER_THREAD = None
WORKER_START_MUTEX = threading.Lock()

def job_log(job, msg):
    job.setdefault("logs", []).append({"time": _now(), "msg": msg})

def pick_next_job():
    """
    Safer queue: pick one pending job and mark running atomically (within lock).
    """
    def _pick():
        jobs = get_jobs()
        for j in jobs:
            if j["status"] == "pending":
                j["status"] = "running"
                j["started_at"] = _now()
                job_log(j, "Picked by worker.")
                save_jobs(jobs)
                return j
        return None

    return with_jobs_lock(_pick)

def update_job(job_id, update_fn):
    def _update():
        jobs = get_jobs()
        for j in jobs:
            if j["id"] == job_id:
                update_fn(j)
                save_jobs(jobs)
                return True
        return False
    return with_jobs_lock(_update)

def worker_loop():
    while WORKER_RUNNING:
        job = pick_next_job()
        if not job:
            time.sleep(2)
            continue

        uid = job["user_id"]
        sfile = session_path(uid)

        if not os.path.exists(sfile):
            def fail(j):
                j["status"] = "failed"
                job_log(j, "User WhatsApp not connected (no session file).")
                j["finished_at"] = _now()
            update_job(job["id"], fail)
            set_state(uid, "failed", "No active WhatsApp session. Reconnect from /connect.")
            continue

        numbers = job.get("numbers", [])
        image_path = job.get("image_path")
        caption = job.get("caption", "")
        session_expired = False

        for n in numbers:
            try:
                update_job(job["id"], lambda j: job_log(j, f"Sending to {n}..."))
                wa_send_image(uid, n, image_path, caption)
                update_job(job["id"], lambda j: job_log(j, f"Sent to {n} OK."))

                # Rate limit (very important)
                time.sleep(4)

            except Exception as e:
                err = str(e)
                update_job(job["id"], lambda j: job_log(j, f"FAILED to {n}: {err}"))
                if "session expired" in err.lower():
                    clear_user_session(uid)
                    set_state(uid, "failed", "WhatsApp session expired. Reconnect from /connect.")
                    session_expired = True
                    update_job(job["id"], lambda j: job_log(j, "Stopped job: session expired and local session was cleared."))
                    break
                time.sleep(4)

        def done(j):
            j["status"] = "failed" if session_expired else "done"
            j["finished_at"] = _now()
            if session_expired:
                job_log(j, "Job stopped due to expired session.")
            else:
                job_log(j, "Job completed.")
        update_job(job["id"], done)

def ensure_worker_started():
    global WORKER_THREAD
    with WORKER_START_MUTEX:
        if WORKER_THREAD and WORKER_THREAD.is_alive():
            return
        WORKER_THREAD = threading.Thread(target=worker_loop, daemon=True)
        WORKER_THREAD.start()

# =========================================================
# UI Templates (kept inline to reduce files)
# =========================================================
BASE_HTML = """
<!doctype html>
<html>
<head>
  <title>WhatsApp Sender</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body{font-family:Arial;margin:20px;background:#0b141a;color:#e9edef;}
    .card{background:#111b21;padding:16px;border-radius:10px;margin-bottom:14px;}
    input,textarea{width:100%;padding:10px;border-radius:8px;border:1px solid #2a3942;background:#0b141a;color:#e9edef;}
    button{padding:10px 14px;border-radius:8px;border:none;background:#00a884;color:white;font-weight:bold;cursor:pointer;}
    a{color:#00a884;text-decoration:none;}
    .row{display:flex;gap:12px;flex-wrap:wrap;}
    .col{flex:1;min-width:250px;}
    .status{padding:8px;border-radius:8px;background:#0b141a;border:1px solid #2a3942;}
    pre{background:#0b141a;padding:10px;border-radius:8px;overflow:auto;border:1px solid #2a3942;}
  </style>
</head>
<body>
  <h2>WhatsApp Sender (Flask + Playwright)</h2>
  <div class="card">
    {{ content|safe }}
  </div>
</body>
</html>
"""

# =========================================================
# Routes
# =========================================================
@app.before_request
def _ensure_worker_running():
    ensure_worker_started()

@app.route("/")
def index():
    if get_user():
        return redirect(url_for("dashboard"))

    content = """
    <h3>Login / Register</h3>
    <form method="POST" action="/login">
      <label>Username</label>
      <input name="username" placeholder="e.g. anil" required>
      <br><br>
      <button type="submit">Continue</button>
    </form>
    """
    return render_template_string(BASE_HTML, content=content)

@app.route("/login", methods=["POST"])
def login():
    username = request.form.get("username", "").strip()
    if not username:
        return "Username required", 400

    users = get_users()
    for u in users:
        if u["username"] == username:
            session["user_id"] = u["id"]
            return redirect(url_for("dashboard"))

    new_user = {
        "id": str(uuid.uuid4()),
        "username": username,
        "created_at": _now()
    }
    users.append(new_user)
    save_users(users)

    session["user_id"] = new_user["id"]
    return redirect(url_for("dashboard"))

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/dashboard")
def dashboard():
    user = get_user()
    if not user:
        return redirect(url_for("index"))

    connected = is_connected(user["id"])
    state = get_state(user["id"])

    content = f"""
    <div class="row">
      <div class="col">
        <h3>Welcome, {user['username']}</h3>
        <div class="status">
          <b>Connection:</b> {"CONNECTED ✅" if connected else "NOT CONNECTED ❌"}<br>
          <b>Status:</b> {state["status"]}<br>
          <b>Message:</b> {state["message"]}<br>
          <b>Updated:</b> {state["updated_at"]}
        </div>
        <br>
        <a href="/connect"><button>Connect WhatsApp</button></a>
        <a href="/send"><button>Send Image</button></a>
        <a href="/jobs"><button>Jobs</button></a>
        <a href="/logout"><button>Logout</button></a>
      </div>
      <div class="col">
        <h3>How this works</h3>
        <ul>
          <li>Click <b>Connect WhatsApp</b></li>
          <li>Scan QR shown in browser</li>
          <li>Session saved on server per user</li>
          <li>Create jobs (numbers + caption + image)</li>
          <li>Worker sends in background</li>
        </ul>
        <p><b>Important:</b> use a dedicated WhatsApp number for automation.</p>
      </div>
    </div>
    """
    return render_template_string(BASE_HTML, content=content)

@app.route("/connect")
def connect():
    user = get_user()
    if not user:
        return redirect(url_for("index"))

    start_connect(user["id"])
    state = get_state(user["id"])

    content = f"""
    <h3>Connect WhatsApp</h3>
    <p>User: <b>{user['username']}</b></p>
    <div class="status">
      <b>Status:</b> {state["status"]}<br>
      <b>Message:</b> {state["message"]}<br>
      <b>Updated:</b> {state["updated_at"]}
    </div>
    <br>

    <p>Refresh this page until QR appears. After scanning, refresh again.</p>

    <div class="card">
      <h4>QR Code</h4>
      <img id="qrimg" src="/qr.png?ts={int(time.time())}" style="max-width:280px;border-radius:12px;border:1px solid #2a3942;">
      <p style="font-size:12px;opacity:0.85;">QR refreshes automatically every 3 seconds.</p>
    </div>

    <script>
      setInterval(function () {{
        var img = document.getElementById("qrimg");
        if (img) {{
          img.src = "/qr.png?ts=" + Date.now();
        }}
      }}, 3000);
    </script>

    <br>
    <a href="/dashboard"><button>Back</button></a>
    <a href="/connect"><button>Refresh</button></a>
    """
    return render_template_string(BASE_HTML, content=content)

@app.route("/qr.png")
def qr_png():
    user = get_user()
    if not user:
        return "Not logged in", 403

    p = qr_path(user["id"])
    if not os.path.exists(p):
        # create empty placeholder
        from io import BytesIO
        import base64
        # 1x1 transparent PNG
        data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO0p6z8AAAAASUVORK5CYII=")
        resp = send_file(BytesIO(data), mimetype="image/png")
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    resp = send_file(p, mimetype="image/png")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

@app.route("/send")
def send():
    user = get_user()
    if not user:
        return redirect(url_for("index"))

    connected = is_connected(user["id"])

    if not connected:
        content = """
        <h3>Send Image</h3>
        <p style="color:#ff8080;">WhatsApp not connected. Connect first.</p>
        <a href="/connect"><button>Connect WhatsApp</button></a>
        <a href="/dashboard"><button>Back</button></a>
        """
        return render_template_string(BASE_HTML, content=content)

    content = """
    <h3>Create Send Job</h3>
    <form method="POST" action="/create_job" enctype="multipart/form-data">
      <label>Numbers (comma separated)</label>
      <input name="numbers" placeholder="9198xxxxxxx, 9187xxxxxxx" required>
      <br><br>

      <label>Caption</label>
      <input name="caption" placeholder="Hello" value="">
      <br><br>

      <label>Image</label>
      <input type="file" name="image" required>
      <br><br>

      <button type="submit">Create Job</button>
    </form>

    <br>
    <a href="/dashboard"><button>Back</button></a>
    """
    return render_template_string(BASE_HTML, content=content)

@app.route("/create_job", methods=["POST"])
def create_job():
    user = get_user()
    if not user:
        return redirect(url_for("index"))

    numbers_raw = request.form.get("numbers", "").strip()
    caption = request.form.get("caption", "").strip()

    if not numbers_raw:
        return "Numbers required", 400

    f = request.files.get("image")
    if not f:
        return "Image required", 400

    # store image
    filename = f"{uuid.uuid4()}_{f.filename}"
    image_path = os.path.join(UPLOAD_DIR, filename)
    f.save(image_path)

    numbers = [x.strip() for x in numbers_raw.split(",") if x.strip()]

    job = {
        "id": str(uuid.uuid4()),
        "user_id": user["id"],
        "numbers": numbers,
        "caption": caption,
        "image_path": image_path,
        "status": "pending",
        "created_at": _now(),
        "logs": []
    }

    def _add():
        jobs = get_jobs()
        jobs.append(job)
        save_jobs(jobs)

    with_jobs_lock(_add)

    return redirect(url_for("jobs"))

@app.route("/jobs")
def jobs():
    user = get_user()
    if not user:
        return redirect(url_for("index"))

    jobs = get_jobs()
    my_jobs = [j for j in jobs if j["user_id"] == user["id"]]
    my_jobs.sort(key=lambda x: x.get("created_at", ""), reverse=True)

    html_jobs = ""
    for j in my_jobs:
        logs = "".join([f"<li>{l['time']} - {l['msg']}</li>" for l in j.get("logs", [])][-30:])
        html_jobs += f"""
        <div class="card">
          <b>Job ID:</b> {j['id']}<br>
          <b>Status:</b> {j['status']}<br>
          <b>Numbers:</b> {", ".join(j['numbers'])}<br>
          <b>Caption:</b> {j['caption']}<br>
          <b>Created:</b> {j['created_at']}<br>
          <b>Image:</b> {j['image_path']}<br>
          <h4>Logs (last 30)</h4>
          <ul>{logs}</ul>
        </div>
        """

    content = f"""
    <h3>My Jobs</h3>
    <a href="/dashboard"><button>Back</button></a>
    <a href="/jobs"><button>Refresh</button></a>
    <br><br>
    {html_jobs if html_jobs else "<p>No jobs yet.</p>"}
    """
    return render_template_string(BASE_HTML, content=content)

@app.route("/api/state")
def api_state():
    user = get_user()
    if not user:
        return jsonify({"error": "not logged in"}), 403

    return jsonify({
        "connected": is_connected(user["id"]),
        "state": get_state(user["id"])
    })

if __name__ == "__main__":
    # create json files if missing
    if not os.path.exists(USERS_FILE):
        save_json(USERS_FILE, [])
    if not os.path.exists(JOBS_FILE):
        save_json(JOBS_FILE, [])

    # In debug mode, prevent duplicate worker threads from Flask reloader.
    debug_mode = True
    if (not debug_mode) or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        ensure_worker_started()

    app.run(host="0.0.0.0", port=5000, debug=debug_mode, use_reloader=False)
