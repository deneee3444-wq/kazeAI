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

TURNSTILE_DOM_SELECTOR = (
    'iframe[src*="challenges.cloudflare.com"], '
    'iframe[src*="turnstile"], '
    'iframe[title*="Cloudflare"], '
    'iframe[title*="cloudflare"], '
    'iframe[title*="challenge"], '
    ".cf-turnstile"
)

TURNSTILE_CLICK_SELECTOR = (
    "input[type='checkbox'], "
    ".ctp-checkbox-label, "
    "#challenge-stage"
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

        self.ready_event.wait(timeout=60)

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

        last_turnstile_attempt = 0.0
        last_turnstile_state: str | None = None

        try:
            context = launch_persistent_context(**context_kwargs)

            page = (
                context.pages[0]
                if context.pages
                else context.new_page()
            )

            def read_turnstile_response() -> str | None:
                """
                Ana sayfa ve bütün iframe'lerdeki Turnstile response
                alanını kontrol eder.
                """
                try:
                    frames = list(page.frames)
                except Exception:
                    return None

                for frame in frames:
                    try:
                        element = frame.query_selector(
                            '[name="cf-turnstile-response"]'
                        )

                        if not element:
                            continue

                        value = (
                            element.input_value()
                            or element.get_attribute("value")
                        )

                        if value and len(value) > 20:
                            return value

                    except Exception:
                        # Frame bu sırada kapanmış veya değişmiş olabilir.
                        continue

                return None

            def get_turnstile_frames() -> list:
                """
                URL'sinden Cloudflare/Turnstile olduğu anlaşılan frame'leri
                döndürür. Frame'in görünür olması burada şart değildir.
                """
                try:
                    frames = list(page.frames)
                except Exception:
                    return []

                turnstile_frames = []

                for frame in frames:
                    try:
                        frame_url = (frame.url or "").lower()
                    except Exception:
                        continue

                    if any(
                        hint in frame_url
                        for hint in TURNSTILE_FRAME_HINTS
                    ):
                        turnstile_frames.append(frame)

                return turnstile_frames

            def turnstile_exists_in_dom() -> bool:
                """
                Frame henüz yüklenmemiş olsa bile Turnstile iframe'i veya
                .cf-turnstile taşıyıcısının DOM'da olup olmadığını kontrol eder.
                """
                try:
                    return page.locator(
                        TURNSTILE_DOM_SELECTOR
                    ).count() > 0
                except Exception:
                    return False

            def report_turnstile_state(state: str) -> None:
                """Aynı durumu sürekli yazdırmamak için yalnızca değişimi bildirir."""
                nonlocal last_turnstile_state

                if state == last_turnstile_state:
                    return

                last_turnstile_state = state

                messages = {
                    "waiting": (
                        "Cloudflare/Turnstile alanı tespit edildi; "
                        "tıklanabilir kutu henüz hazır veya görünür "
                        "değil. Takip ediliyor..."
                    ),
                    "clicked": (
                        "Etkileşimli Cloudflare/Turnstile kutusu "
                        "tespit edildi ve tıklandı."
                    ),
                    "solved": (
                        "Turnstile token alanı doldu."
                    ),
                }

                message = messages.get(state)
                if message:
                    print(f"[4/7] {message}", flush=True)

            def try_click_turnstile() -> str:
                """
                Turnstile durumunu tespit eder ve etkileşimli kutu varsa tıklar.

                Dönüş değerleri:
                - solved: Token zaten mevcut.
                - clicked: Görünür etkileşimli alana tıklandı.
                - waiting: Turnstile mevcut fakat tıklanabilir kutu henüz yok.
                - not_found: Sayfada Turnstile tespit edilmedi.
                - closed: Sayfa kapalı.
                """
                nonlocal last_turnstile_attempt

                try:
                    if page.is_closed():
                        return "closed"
                except Exception:
                    return "closed"

                if captured_token:
                    return "solved"

                if read_turnstile_response():
                    return "solved"

                frames = get_turnstile_frames()
                exists_in_dom = turnstile_exists_in_dom()

                # Görünürlükten bağımsız olarak frame ve DOM varlığını
                # kontrol et. Böylece sonradan açılan tıklamalı widget
                # kaçırılmaz.
                if not frames and not exists_in_dom:
                    return "not_found"

                now = time.monotonic()

                if (
                    now - last_turnstile_attempt
                    < TURNSTILE_CLICK_INTERVAL
                ):
                    return "waiting"

                for frame in frames:
                    # Önce bilinen checkbox ve challenge elementlerini dene.
                    try:
                        candidates = frame.locator(
                            TURNSTILE_CLICK_SELECTOR
                        )

                        candidate_count = min(
                            candidates.count(),
                            5,
                        )

                        for index in range(candidate_count):
                            candidate = candidates.nth(index)

                            try:
                                # Frame'in kendisi başta gizli olabilir.
                                # Burada yalnızca gerçekten etkileşime
                                # açılmış elemente tıklıyoruz.
                                if not candidate.is_visible():
                                    continue

                                last_turnstile_attempt = (
                                    time.monotonic()
                                )

                                candidate.click(timeout=1200)
                                return "clicked"

                            except Exception:
                                continue

                    except Exception:
                        pass

                    # Checkbox ayrı bir element olarak bulunamazsa,
                    # görünür Turnstile body'si üzerinden tıklamayı dene.
                    try:
                        body = frame.locator("body").first

                        if (
                            body.count() > 0
                            and body.is_visible()
                        ):
                            last_turnstile_attempt = (
                                time.monotonic()
                            )

                            body.click(timeout=1200)
                            return "clicked"

                    except Exception:
                        continue

                # Turnstile var ancak görünmez/otomatik modda olabilir
                # veya etkileşimli kutu henüz oluşmamış olabilir.
                return "waiting"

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

            self.ready_event.set()

            while True:
                try:
                    task = self.task_queue.get(timeout=0.5)

                except queue.Empty:
                    # Worker boştayken de Turnstile sonradan görünür
                    # hale gelirse yakalayabilmek için kontrol et.
                    state = try_click_turnstile()
                    report_turnstile_state(state)
                    continue

                if task is None:
                    break

                action = task.get("action")
                reply_event = task.get("reply_event")
                reply_data = task.get("reply_data")

                if action == "open_kaze":
                    try:
                        captured_token = None
                        last_turnstile_attempt = 0.0
                        last_turnstile_state = None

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
                            timeout=60000,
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
                                    timeout=20000,
                                )
                                start_btn.click()

                                email_input.wait_for(
                                    state="visible",
                                    timeout=15000,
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
                                timeout=10000,
                            )

                            # Buton pasifken Turnstile'ı kontrol et.
                            # Görünür olmayan widget "yok" sayılmaz.
                            state = try_click_turnstile()
                            report_turnstile_state(state)

                            for _ in range(20):
                                if not submit_btn.is_disabled():
                                    break

                                state = try_click_turnstile()
                                report_turnstile_state(state)

                                page.wait_for_timeout(150)

                            submit_btn.click()

                        except Exception as exc:
                            reply_data[
                                "form_warning"
                            ] = str(exc)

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

                        else:
                            token = (
                                captured_token
                                or read_turnstile_response()
                            )

                            if token:
                                report_turnstile_state(
                                    "solved"
                                )
                                reply_data["token"] = token

                            else:
                                # Token henüz yoksa Turnstile'ın DOM/frame
                                # durumunu kontrol et. Etkileşimli kutu
                                # oluştuysa tıkla.
                                state = try_click_turnstile()
                                report_turnstile_state(state)

                                reply_data[
                                    "turnstile_state"
                                ] = state

                                # Tıklamayla eşzamanlı token oluştuysa
                                # bir sonraki döngüyü beklemeden oku.
                                reply_data["token"] = (
                                    captured_token
                                    or read_turnstile_response()
                                )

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
