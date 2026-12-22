import os
import uuid
import requests
from flask import Flask, jsonify, render_template_string, request

import kazeAI

app = Flask(__name__)

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="tr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Kaze.ai Hesap & Kredi Kontrol</title>
    <style>
        * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
        body { background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; display: flex; justify-content: center; }
        .container { width: 100%; max-width: 640px; background: #1e293b; padding: 24px; border-radius: 12px; box-shadow: 0 10px 25px rgba(0,0,0,0.4); }
        h1 { margin-top: 0; font-size: 1.5rem; color: #38bdf8; }
        label { display: block; margin: 14px 0 6px; font-size: 0.9rem; color: #94a3b8; }
        select, input { width: 100%; padding: 10px 12px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #f8fafc; font-size: 0.95rem; }
        button { margin-top: 18px; width: 100%; padding: 12px; border: none; border-radius: 8px; background: #0284c7; color: #fff; font-size: 1rem; font-weight: 600; cursor: pointer; }
        button:hover { background: #0369a1; }
        button:disabled { background: #475569; cursor: not-allowed; }
        .box { margin-top: 20px; padding: 14px; border-radius: 8px; background: #0f172a; border: 1px solid #334155; white-space: pre-wrap; font-size: 0.9rem; line-height: 1.5; }
        .error { border-color: #ef4444; color: #fca5a5; }
        .success { border-color: #22c55e; color: #86efac; }
    </style>
</head>
<body>
    <div class="container">
        <h1>Kaze.ai Hesap & Kredi Kontrol</h1>
        <form id="kazeForm">
            <label for="domain">Geçici E-posta Domaini</label>
            <select id="domain" name="domain">
                {% for d in domains %}
                <option value="{{ d }}">{{ d }}</option>
                {% endfor %}
            </select>

            <label for="proxy">Proxy (Opsiyonel)</label>
            <input type="text" id="proxy" name="proxy" placeholder="http://user:pass@ip:port (boş bırakılabilir)">

            <button type="submit" id="submitBtn">Hesap Oluştur ve Kredi Kontrol Et</button>
        </form>

        <div id="result" class="box" style="display:none;"></div>
    </div>

    <script>
        const form = document.getElementById("kazeForm");
        const btn = document.getElementById("submitBtn");
        const resultBox = document.getElementById("result");

        form.addEventListener("submit", async (e) => {
            e.preventDefault();
            btn.disabled = true;
            btn.textContent = "İşlem yapılıyor (tarayıcı & kod bekleniyor)...";
            resultBox.style.display = "block";
            resultBox.className = "box";
            resultBox.textContent = "İstek gönderildi, CloakBrowser ile token alınıyor...";

            try {
                const res = await fetch("/run", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        domain: document.getElementById("domain").value,
                        proxy: document.getElementById("proxy").value.trim()
                    })
                });
                const data = await res.json();
                if (!res.ok || !data.ok) {
                    resultBox.className = "box error";
                    resultBox.textContent = "Hata: " + (data.error || "Bilinmeyen hata");
                } else {
                    resultBox.className = "box success";
                    resultBox.textContent =
                        "E-posta     : " + data.email + "\\n" +
                        "User ID     : " + data.user_id + "\\n" +
                        "Kod         : " + data.code + "\\n" +
                        "Doğrulandı  : " + data.email_verified + "\\n" +
                        "Plan        : " + data.current_plan + "\\n" +
                        "Genel Kredi : " + data.available_credits + " / " + data.total_credits + "\\n\\n" +
                        "Loglar:\\n" + data.logs.join("\\n");
                }
            } catch (err) {
                resultBox.className = "box error";
                resultBox.textContent = "Bağlantı hatası: " + err.message;
            } finally {
                btn.disabled = false;
                btn.textContent = "Hesap Oluştur ve Kredi Kontrol Et";
            }
        });
    </script>
</body>
</html>
"""


@app.route("/", methods=["GET"])
def index():
    return render_template_string(HTML_TEMPLATE, domains=kazeAI.WHITE_LIST_DOMAINS)


@app.route("/run", methods=["POST"])
def run_kaze():
    data = request.get_json(silent=True) or {}
    domain = data.get("domain") or kazeAI.WHITE_LIST_DOMAINS[0]
    if domain not in kazeAI.WHITE_LIST_DOMAINS:
        return jsonify({"ok": False, "error": "Geçersiz domain seçimi."}), 400

    proxy = (data.get("proxy") or os.environ.get("PROXY", "")).strip()

    logs = []
    try:
        device_id = str(uuid.uuid4())
        posthog_session_id = str(uuid.uuid4())
        mail_session = requests.Session()
        kaze_session = requests.Session()

        logs.append(f"[1/7] Kimlik oluşturuldu: {device_id}")

        user_id, anon_token = kazeAI.create_anonymous_firebase_user(kaze_session)
        logs.append(f"[2/7] Anonim user_id alındı: {user_id}")

        email = kazeAI.get_new_email(mail_session, domain)
        logs.append(f"[3/7] Geçici e-posta: {email}")

        turnstile_token = kazeAI.get_turnstile_token_via_browser(email=email, proxy_url=proxy)
        if not turnstile_token:
            return jsonify({"ok": False, "error": "Tarayıcıdan Turnstile token alınamadı.", "logs": logs}), 500
        logs.append("[4/7] Turnstile token tarayıcıdan otomatik alındı.")

        kazeAI.send_verification_code(
            kaze_session,
            email=email,
            turnstile_token=turnstile_token,
            anon_token=anon_token,
            device_id=device_id,
            user_id=user_id,
            session_id=posthog_session_id,
        )
        logs.append("[4/7] Doğrulama kodu gönderildi.")

        code = kazeAI.wait_for_verification_code(mail_session)
        logs.append(f"[5/7] Doğrulama kodu alındı: {code}")

        custom_token = kazeAI.create_custom_user(
            kaze_session,
            email=email,
            code=code,
            user_id=user_id,
            anon_token=anon_token,
            device_id=device_id,
            session_id=posthog_session_id,
        )
        auth_data = kazeAI.sign_in_with_custom_token(kaze_session, custom_token)
        id_token = auth_data["idToken"]
        lookup_data = kazeAI.lookup_account(kaze_session, id_token)
        verified = lookup_data.get("users", [{}])[0].get("emailVerified", False)
        logs.append(f"[6/7] Firebase girişi başarılı (emailVerified={verified})")

        me_data = kazeAI.fetch_me(
            kaze_session,
            id_token=id_token,
            device_id=device_id,
            user_id=user_id,
            session_id=posthog_session_id,
        )
        logs.append("[7/7] Hesap ve kredi bilgileri alındı.")

        credits_info = me_data.get("user_credits_info") or {}
        add_pkg = credits_info.get("additional_credit_package") or {}

        return jsonify({
            "ok": True,
            "email": me_data.get("email") or email,
            "user_id": me_data.get("user_id") or user_id,
            "code": code,
            "email_verified": verified,
            "current_plan": credits_info.get("current_plan") or "Free",
            "available_credits": add_pkg.get("available_credits", 0),
            "total_credits": add_pkg.get("total_credits", 0),
            "logs": logs,
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "logs": logs}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
