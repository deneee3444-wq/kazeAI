import argparse
import json
import os
import queue
import re
import signal
import threading
import time
import uuid
import requests

# --- Temp Mail Ayarları (mail.howtageek.com) ---
WHITE_LIST_DOMAINS = [
    "howtageek.com",
    "happypetcorner.com",
    "skinnytastea.com",
    "ambitiouskitchena.com",
    "bitesofwellnessa.com",
    "cottercruncha.com",
    "eatingbirdfooda.com",
    "foodfaithfitnessa.com",
    "foodpoliticsa.com",
    "healthyrecipesblogsa.com",
    "lizshealthytabla.com",
    "nutritionstrippeda.com",
    "thehealthymavena.com",
    "thekitchna.com",
    "verywellfita.com",
]
MAIL_BASE_URL = "https://mail.howtageek.com"
MAIL_HEADERS = {
    "accept": "application/json",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
    ),
    "referer": f"{MAIL_BASE_URL}/",
}

# --- Kaze.ai & Firebase API Ayarları ---
FIREBASE_API_KEY = "AIzaSyC3hx8Nwe1KldaC3rvbTvPAT4mzPI5-rPI"
FIREBASE_BASE_URL = "https://identitytoolkit.googleapis.com/v1"
KAZE_BASE_URL = "https://kaze.ai/api/backend/users"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)


def log(step: str, message: str) -> None:
    print(f"[{step}] {message}")


def get_new_email(mail_session: requests.Session, domain: str) -> str:
    """Sayıyla başlamayan rastgele bir geçici e-posta adresi oluşturur."""
    while True:
        res = mail_session.get(
            f"{MAIL_BASE_URL}/session/reset",
            params={"domain": domain},
            headers=MAIL_HEADERS,
            timeout=120,
        )
        res.raise_for_status()
        address = res.json().get("address", "")
        prefix = address.split("@")[0]
        if prefix and not prefix[0].isdigit():
            return address
        time.sleep(0.5)


def extract_verification_code(subject: str, html_content: str, text_content: str) -> str | None:
    """E-posta içeriğinden 6 haneli doğrulama kodunu ayıklar."""
    plain_html = re.sub(r"<[^>]+>", " ", html_content or "")
    combined = f"{subject or ''}\n{text_content or ''}\n{plain_html}"
    matches = re.findall(r"\b(\d{6})\b", combined)
    if matches:
        return matches[0]
    return None


def wait_for_verification_code(
    mail_session: requests.Session,
    timeout_seconds: int = 120,
    check_interval: int = 3,
) -> str:
    """Gelen kutusunu kontrol ederek 6 haneli doğrulama kodunu bekler."""
    last_seq = 0
    deadline = time.time() + timeout_seconds

    while time.time() < deadline:
        try:
            res = mail_session.get(
                f"{MAIL_BASE_URL}/messages/messagesAfter/{last_seq}",
                headers=MAIL_HEADERS,
                timeout=20,
            )
            data = res.json()
            messages = data.get("messages", [])

            for msg_summary in messages:
                msg_id = msg_summary.get("id")
                detail_res = mail_session.get(
                    f"{MAIL_BASE_URL}/messages/{msg_id}",
                    headers=MAIL_HEADERS,
                    timeout=20,
                )
                msg_data = detail_res.json().get("message", {})
                subject = msg_data.get("subject", "")
                html_content = msg_data.get("html", "")
                text_content = msg_data.get("text", "")

                code = extract_verification_code(subject, html_content, text_content)
                if code:
                    return code

            if messages:
                last_seq = data.get("nextIndex", last_seq)
        except requests.RequestException:
            pass

        time.sleep(check_interval)

    raise TimeoutError("Doğrulama kodu belirlenen süre içinde gelmedi.")


def build_firebase_headers() -> dict:
    return {
        "accept": "*/*",
        "accept-language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        "content-type": "application/json",
        "origin": "https://kaze.ai",
        "referer": "https://kaze.ai/tr",
        "user-agent": USER_AGENT,
        "x-client-version": "Chrome/JsCore/12.11.0/FirebaseCore-web",
        "x-firebase-gmpid": "1:898747634367:web:07905bf6473a588fe96c0a",
    }


def build_kaze_headers(
    bearer_token: str,
    device_id: str,
    user_id: str,
    session_id: str,
    extra: dict | None = None,
) -> dict:
    headers = {
        "accept": "*/*",
        "accept-language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        "authorization": f"Bearer {bearer_token}",
        "cache-control": "no-cache",
        "content-type": "application/json",
        "origin": "https://kaze.ai",
        "pragma": "no-cache",
        "referer": "https://kaze.ai/tr",
        "user-agent": USER_AGENT,
        "x-device-id": device_id,
        "x-locale": "tr",
        "x-posthog-distinct-id": user_id,
        "x-posthog-session-id": session_id,
    }
    if extra:
        headers.update(extra)
    return headers


def raise_with_body(res: requests.Response) -> None:
    if not res.ok:
        raise RuntimeError(f"HTTP {res.status_code} ({res.url}): {res.text}")


def create_anonymous_firebase_user(session: requests.Session) -> tuple[str, str]:
    """Her çalıştırmada rastgele yeni bir anonim Firebase kullanıcısı ve token üretir."""
    url = f"{FIREBASE_BASE_URL}/accounts:signUp?key={FIREBASE_API_KEY}"
    res = session.post(
        url,
        headers=build_firebase_headers(),
        json={"returnSecureToken": True},
        timeout=20,
    )
    raise_with_body(res)
    data = res.json()
    return data["localId"], data["idToken"]


def get_turnstile_token_via_browser(
    email: str,
    target_url: str = "https://kaze.ai/tr",
    proxy_url: str | None = None,
) -> str:
    """BrowserManager (CloakBrowser) üzerinden kaze.ai giriş formunu açar ve token alır."""
    from browser_manager import BrowserManager

    effective_proxy = proxy_url if proxy_url is not None else os.environ.get("PROXY", "")
    log("4/7", f"BrowserManager başlatılıyor (proxy={effective_proxy or 'yok'})...")
    manager = BrowserManager(proxy=effective_proxy, headless=True)

    prev_handlers = {}

    def handle_exit_signal(signum, frame) -> None:
        manager.close()
        raise SystemExit(128 + signum)

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, handle_exit_signal)
            except Exception:
                pass

    try:
        res = manager.open_kaze(email=email, target_url=target_url)
        log("4/7", f"Tarayıcıda sayfa açıldı: {target_url}")
        if res.get("form_warning"):
            log("4/7", f"Form otomatik tetiklenemedi ({res['form_warning']}); tarayıcıdan manuel devam edebilirsiniz.")
        else:
            log("4/7", "E-posta forma yazıldı ve gönderildi; Turnstile token bekleniyor...")

        input_queue: queue.Queue[str] = queue.Queue()
        prompt_ready = threading.Event()
        prompt_ready.set()

        def read_input() -> None:
            while not manager.closed:
                prompt_ready.wait()
                if manager.closed:
                    break
                prompt_ready.clear()
                try:
                    line = input(
                        "Açılan tarayıcıda doğrulamayı tamamlayıp Enter'a basın "
                        "(veya token'ı doğrudan yapıştırın): "
                    )
                    input_queue.put(line.strip())
                except EOFError:
                    break

        input_thread = threading.Thread(target=read_input, daemon=True)
        input_thread.start()

        while True:
            state = manager.read_turnstile_token()
            if state.get("closed"):
                raise SystemExit("Tarayıcı penceresi kapatıldı, oturum temizlendi.")
            if state.get("token"):
                log("4/7", "Turnstile token tarayıcıdan otomatik alındı.")
                return state["token"]

            try:
                user_input = input_queue.get(timeout=0.3)
            except queue.Empty:
                continue

            if user_input:
                return user_input

            token = manager.read_turnstile_token().get("token")
            if token:
                return token

            print("[!] Turnstile token henüz bulunamadı. Doğrulamayı tamamlayıp tekrar Enter'a basın.")
            prompt_ready.set()
    finally:
        manager.close()
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except Exception:
                pass


def send_verification_code(
    session: requests.Session,
    email: str,
    turnstile_token: str,
    anon_token: str,
    device_id: str,
    user_id: str,
    session_id: str,
) -> dict:
    url = f"{KAZE_BASE_URL}/v1/send_code"
    headers = build_kaze_headers(anon_token, device_id, user_id, session_id)
    payload = {
        "email": email,
        "turnstile_token": turnstile_token,
    }
    res = session.post(url, headers=headers, json=payload, timeout=20)
    raise_with_body(res)
    return res.json()


def create_custom_user(
    session: requests.Session,
    email: str,
    code: str,
    user_id: str,
    anon_token: str,
    device_id: str,
    session_id: str,
) -> str:
    url = f"{KAZE_BASE_URL}/v1/create_custom_user"
    headers = build_kaze_headers(anon_token, device_id, user_id, session_id)
    payload = {
        "email": email,
        "code": code,
        "user_id": user_id,
    }
    res = session.post(url, headers=headers, json=payload, timeout=20)
    raise_with_body(res)
    return res.json()["custom_token"]


def sign_in_with_custom_token(session: requests.Session, custom_token: str) -> dict:
    url = f"{FIREBASE_BASE_URL}/accounts:signInWithCustomToken?key={FIREBASE_API_KEY}"
    res = session.post(
        url,
        headers=build_firebase_headers(),
        json={"token": custom_token, "returnSecureToken": True},
        timeout=20,
    )
    raise_with_body(res)
    return res.json()


def lookup_account(session: requests.Session, id_token: str) -> dict:
    url = f"{FIREBASE_BASE_URL}/accounts:lookup?key={FIREBASE_API_KEY}"
    res = session.post(
        url,
        headers=build_firebase_headers(),
        json={"idToken": id_token},
        timeout=20,
    )
    raise_with_body(res)
    return res.json()


def fetch_me(
    session: requests.Session,
    id_token: str,
    device_id: str,
    user_id: str,
    session_id: str,
) -> dict:
    url = f"{KAZE_BASE_URL}/v2/me"
    headers = build_kaze_headers(
        id_token,
        device_id,
        user_id,
        session_id,
        extra={
            "x-event-source-url": "https://kaze.ai/tr",
            "x-posthog-channel-type": "Referral(kaze.ai)",
            "x-posthog-initial-first-url": "https://kaze.ai/tr",
        },
    )
    res = session.post(url, headers=headers, json={"invite_code": None}, timeout=20)
    raise_with_body(res)
    return res.json()


def print_credit_summary(me_data: dict) -> None:
    credits_info = me_data.get("user_credits_info") or {}
    add_pkg = credits_info.get("additional_credit_package") or {}
    spec_pkg = credits_info.get("special_credit_package") or {}

    print("\n" + "=" * 50)
    print("HESAP & KREDİ ÖZETİ")
    print("=" * 50)
    print(f"E-posta       : {me_data.get('email')}")
    print(f"User ID       : {me_data.get('user_id')}")
    print(f"Mevcut Plan   : {credits_info.get('current_plan') or 'Free'}")
    print(f"Genel Kredi   : {add_pkg.get('available_credits', 0)} / {add_pkg.get('total_credits', 0)}")

    for detail in add_pkg.get("credit_details", []):
        print(
            f"  - {detail.get('credit_type')}: "
            f"{detail.get('available_credits', 0)} / {detail.get('total_credits', 0)}"
        )

    for detail in spec_pkg.get("credit_details", []):
        print(
            f"  - {detail.get('product_name', 'Özel Kredi')}: "
            f"{detail.get('available_credits', 0)} / {detail.get('total_credits', 0)}"
        )
    print("=" * 50)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Kaze.ai hesap ve kredi kontrol scripti")
    parser.add_argument(
        "--turnstile-token",
        default=os.environ.get("KAZE_TURNSTILE_TOKEN", ""),
        help="Tarayıcıdan alınan Cloudflare Turnstile token (veya KAZE_TURNSTILE_TOKEN env)",
    )
    parser.add_argument(
        "--domain",
        default=WHITE_LIST_DOMAINS[0],
        choices=WHITE_LIST_DOMAINS,
        help="Kullanılacak geçici e-posta domaini",
    )
    parser.add_argument(
        "--proxy",
        default=os.environ.get("PROXY", ""),
        help="Tarayıcı proxy adresi (kapatmak için boş bırakın veya 'none')",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    turnstile_token = args.turnstile_token.strip()

    device_id = str(uuid.uuid4())
    posthog_session_id = str(uuid.uuid4())

    mail_session = requests.Session()
    kaze_session = requests.Session()

    log("1/7", f"Rastgele kimlik oluşturuldu (device_id={device_id})")

    log("2/7", "Anonim Firebase oturumu açılıyor...")
    user_id, anon_token = create_anonymous_firebase_user(kaze_session)
    log("2/7", f"Anonim user_id alındı: {user_id}")

    log("3/7", f"Geçici e-posta oluşturuluyor ({args.domain})...")
    email = get_new_email(mail_session, args.domain)
    log("3/7", f"Yeni e-posta adresi: {email}")

    log("4/7", "Doğrulama kodu gönderiliyor (send_code)...")
    if not turnstile_token:
        turnstile_token = get_turnstile_token_via_browser(email=email, proxy_url=args.proxy)

    if not turnstile_token:
        raise SystemExit("Hata: Geçerli bir turnstile_token alınamadı.")

    send_res = send_verification_code(
        kaze_session,
        email=email,
        turnstile_token=turnstile_token,
        anon_token=anon_token,
        device_id=device_id,
        user_id=user_id,
        session_id=posthog_session_id,
    )
    log("4/7", f"send_code yanıtı: {json.dumps(send_res, ensure_ascii=False)}")

    log("5/7", "Gelen kutusunda 6 haneli doğrulama kodu bekleniyor...")
    code = wait_for_verification_code(mail_session)
    log("5/7", f"Doğrulama kodu alındı: {code}")

    log("6/7", "Özel kullanıcı oluşturuluyor ve Firebase girişi yapılıyor...")
    custom_token = create_custom_user(
        kaze_session,
        email=email,
        code=code,
        user_id=user_id,
        anon_token=anon_token,
        device_id=device_id,
        session_id=posthog_session_id,
    )
    auth_data = sign_in_with_custom_token(kaze_session, custom_token)
    id_token = auth_data["idToken"]
    lookup_data = lookup_account(kaze_session, id_token)
    verified = lookup_data.get("users", [{}])[0].get("emailVerified", False)
    log("6/7", f"Firebase girişi başarılı (emailVerified={verified})")

    log("7/7", "Güncel hesap ve kredi bilgileri alınıyor (v2/me)...")
    me_data = fetch_me(
        kaze_session,
        id_token=id_token,
        device_id=device_id,
        user_id=user_id,
        session_id=posthog_session_id,
    )
    print_credit_summary(me_data)


if __name__ == "__main__":
    main()
