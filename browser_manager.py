import atexit
import os
import queue
import threading
import time


CURRENT_DIR = os.path.abspath(os.path.dirname(__file__))
PROFILE_DIR = os.path.join(CURRENT_DIR, "browser_profile")

TURNSTILE_FRAME_HINTS = (
    "challenges.cloudflare.com",
    "turnstile",
)
TURNSTILE_CLICK_INTERVAL = 1.5


class BrowserManager:
    """CloakBrowser için thread-safe yönetici."""

    def __init__(
        self,
        proxy: str | None = None,
        headless: bool = True,
        timeout: int = 300,
    ):
        if proxy and proxy.strip().lower() in {
            "none",
            "direct",
            "no",
            "off",
            "",
        }:
            self.proxy = None
        else:
            self.proxy = proxy.strip() if proxy else None

        self.headless = headless
        self.timeout = timeout
        self.task_queue: queue.Queue = queue.Queue()
        self.ready_event = threading.Event()
        self.closed = False
        self._startup_error: Exception | None = None

        self.thread = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name="CloakBrowserWorker",
        )
        self.thread.start()

        self.ready_event.wait(timeout=600)
        if self._startup_error is not None:
            raise self._startup_error

        atexit.register(self.close)

    def _worker_loop(self) -> None:
        from cloakbrowser import launch_persistent_context

        os.makedirs(PROFILE_DIR, exist_ok=True)

        context_kwargs: dict = {
            "user_data_dir": PROFILE_DIR,
            "headless": self.headless,
            "humanize": True,
            "stealth_args": True,
            "args": [
                "--disable-infobars",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1920,1080",
            ],
        }

        if self.proxy:
            context_kwargs["proxy"] = self.proxy

        context = None
        captured_token: str | None = None
        route_registered = False
        last_turnstile_click = 0.0

        try:
            context = launch_persistent_context(**context_kwargs)
            page = (
                context.pages[0]
                if context.pages
                else context.new_page()
            )

            def try_click_turnstile() -> bool:
                """
                Görünür Cloudflare/Turnstile iframe'i varsa onay kutusuna
                tıklamayı dener.

                Token daha önce yakalanmışsa veya son tıklamanın üzerinden
                yeterli süre geçmemişse işlem yapmaz.
                """
                nonlocal last_turnstile_click

                try:
                    if captured_token or page.is_closed():
                        return False
                except Exception:
                    return False

                now = time.monotonic()
                if (
                    now - last_turnstile_click
                    < TURNSTILE_CLICK_INTERVAL
                ):
                    return False

                try:
                    frames = list(page.frames)
                except Exception:
                    return False

                for frame in frames:
                    try:
                        frame_url = (frame.url or "").lower()
                    except Exception:
                        continue

                    if not any(
                        hint in frame_url
                        for hint in TURNSTILE_FRAME_HINTS
                    ):
                        continue

                    # Yalnızca ekranda gerçekten görünür olan iframe'lerle
                    # etkileşime gir. Gizli Turnstile alanlarına tıklama.
                    try:
                        frame_element = frame.frame_element()
                        if not frame_element.is_visible():
                            continue
                    except Exception:
                        continue

                    try:
                        clicked = False

                        candidates = frame.locator(
                            "input[type='checkbox'], "
                            ".ctp-checkbox-label, "
                            "#challenge-stage"
                        )

                        candidate_count = min(
                            candidates.count(),
                            5,
                        )

                        for index in range(candidate_count):
                            candidate = candidates.nth(index)

                            try:
                                if candidate.is_visible():
                                    candidate.click(timeout=60000)
                                    clicked = True
                                    break
                            except Exception:
                                continue

                        # Bazı Turnstile sürümlerinde ayrı bir checkbox
                        # elementi bulunamıyor. Bu durumda kaynak koddaki
                        # yaklaşıma benzer şekilde iframe body'sini dene.
                        if not clicked:
                            body = frame.locator("body").first

                            if (
                                body.count() > 0
                                and body.is_visible()
                            ):
                                body.click(timeout=60000)
                                clicked = True

                        if clicked:
                            last_turnstile_click = time.monotonic()
                            return True

                    except Exception:
                        # Frame işlem sırasında kapanmış veya değişmiş
                        # olabilir. Diğer frame'leri kontrol etmeye devam et.
                        continue

                return False

            self.ready_event.set()

            def on_send_code(route, request) -> None:
                nonlocal captured_token

                try:
                    data = request.post_data_json

                    if (
                        isinstance(data, dict)
                        and data.get("turnstile_token")
                    ):
                        captured_token = data["turnstile_token"]
                except Exception:
                    pass

                route.abort()

            while True:
                try:
                    task = self.task_queue.get(timeout=0.5)
                except queue.Empty:
                    # Worker boşta beklerken de ekrana Turnstile çıkarsa
                    # tıklamayı dene.
                    try_click_turnstile()
                    continue

                if task is None:
                    break

                action = task.get("action")
                reply_event = task.get("reply_event")
                reply_data = task.get("reply_data")

                if action == "open_kaze":
                    try:
                        captured_token = None
                        last_turnstile_click = 0.0

                        if not route_registered:
                            page.route(
                                "**/v1/send_code",
                                on_send_code,
                            )
                            route_registered = True

                        target_url = task["target_url"]
                        email = task["email"]

                        page.goto(
                            target_url,
                            wait_until="domcontentloaded",
                            timeout=1200000,
                        )

                        try:
                            email_input = page.locator(
                                "input#email"
                            )

                            if not email_input.is_visible():
                                start_btn = page.locator(
                                    "header button:has-text("
                                    "\"Kaze'yi ücretsiz deneyin\"), "
                                    "header button:has-text("
                                    "\"Giriş yap\")"
                                ).first

                                start_btn.wait_for(
                                    state="visible",
                                    timeout=120000,
                                )
                                page.keyboard.press("Escape")
                                start_btn.dispatch_event("click")

                                email_input.wait_for(
                                    state="visible",
                                    timeout=105000,
                                )

                            email_input.click()
                            email_input.fill("")
                            email_input.press_sequentially(
                                email,
                                delay=45,
                            )

                            submit_btn = page.locator(
                                'form button[type="submit"]'
                            ).first

                            submit_btn.wait_for(
                                state="visible",
                                timeout=100000,
                            )

                            # Gönder butonu Turnstile nedeniyle pasifse,
                            # bekleme sırasında görünür widget'a tıklamayı
                            # da dene.
                            try_click_turnstile()

                            for _ in range(20):
                                if not submit_btn.is_disabled():
                                    break

                                try_click_turnstile()
                                page.wait_for_timeout(150)

                            submit_btn.click()

                        except Exception as exc:
                            reply_data["form_warning"] = str(exc)

                        reply_data["result"] = True

                    except Exception as exc:
                        reply_data["error"] = str(exc)
                    finally:
                        reply_event.set()

                elif action == "read_turnstile_token":
                    try:
                        if (
                            page.is_closed()
                            or not context.pages
                        ):
                            reply_data["closed"] = True

                        elif captured_token:
                            reply_data["token"] = captured_token

                        else:
                            token = None

                            # Önce mevcut token'ı arka plandaki
                            # cf-turnstile-response alanından okumayı dene.
                            for frame in page.frames:
                                try:
                                    el = frame.query_selector(
                                        '[name="cf-turnstile-response"]'
                                    )

                                    if el:
                                        val = (
                                            el.input_value()
                                            or el.get_attribute("value")
                                        )

                                        if (
                                            val
                                            and len(val) > 20
                                        ):
                                            token = val
                                            break

                                except Exception:
                                    pass

                            # Token henüz yoksa ve ekranda Cloudflare /
                            # Turnstile iframe'i görünüyorsa tıkla.
                            if not token:
                                reply_data[
                                    "turnstile_clicked"
                                ] = try_click_turnstile()

                            reply_data["token"] = token

                    except Exception as exc:
                        reply_data["error"] = str(exc)
                    finally:
                        reply_event.set()

        except Exception as exc:
            self._startup_error = exc
            self.ready_event.set()

        finally:
            self.closed = True

            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass

    def _run_task(
        self,
        action: str,
        **payload,
    ) -> dict:
        reply_event = threading.Event()
        reply_data: dict = {}

        self.task_queue.put({
            "action": action,
            "reply_event": reply_event,
            "reply_data": reply_data,
            **payload,
        })

        if not reply_event.wait(timeout=self.timeout):
            raise TimeoutError(
                f"Tarayıcı görevi zaman aşımına uğradı: {action}"
            )

        if "error" in reply_data:
            raise RuntimeError(reply_data["error"])

        return reply_data

    def open_kaze(
        self,
        email: str,
        target_url: str = "https://kaze.ai/tr",
    ) -> dict:
        return self._run_task(
            "open_kaze",
            email=email,
            target_url=target_url,
        )

    def read_turnstile_token(self) -> dict:
        return self._run_task(
            "read_turnstile_token"
        )

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.task_queue.put(None)
            self.thread.join(timeout=5)
