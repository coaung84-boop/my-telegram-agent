import json
import os
import urllib.error
import urllib.request


def env_str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def send_telegram(token: str, chat_id: int | str, text: str) -> None:
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = [text[i : i + 4000] for i in range(0, len(text), 4000)] or ["OK"]
    for chunk in chunks:
        payload = json.dumps(
            {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            print(f"Telegram send error {e.code}: {body}")


def fetch_tasks_summary() -> str:
    supabase_url = env_str("SUPABASE_URL")
    supabase_key = env_str("SUPABASE_KEY")
    if not supabase_url or not supabase_key:
        return "Supabase env မစုံသေးပါ။ (SUPABASE_URL / SUPABASE_KEY စစ်ပါ)"

    endpoint = f"{supabase_url.rstrip('/')}/rest/v1/tasks?select=id,title,status&limit=10"
    req = urllib.request.Request(
        endpoint,
        headers={
            "apikey": supabase_key,
            "Authorization": f"Bearer {supabase_key}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if not rows:
            return "Tasks ထဲမှာ လက်ရှိ မှတ်တမ်း မရှိပါ။"
        lines = ["📋 Tasks (Latest 10):"]
        for r in rows:
            lines.append(f"- [{r.get('status', 'open')}] {r.get('title', r.get('id'))}")
        return "\n".join(lines)
    except Exception as e:
        return f"Tasks ဖတ်မရပါ: {e}"


def run_ai_summary(prompt: str) -> str:
    api_key = env_str("OPENROUTER_API_KEY")
    if not api_key:
        return "OPENROUTER_API_KEY မထည့်ရသေးပါ။"

    body = json.dumps(
        {
            "model": "openrouter/free",
            "messages": [
                {
                    "role": "system",
                    "content": "Reply concisely in Burmese.",
                },
                {"role": "user", "content": prompt},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = (
            data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
        return content or "AI response ဗလာဖြစ်နေပါတယ်။"
    except Exception as e:
        return f"AI call error: {e}"


def menu_text() -> str:
    return (
        "🤖 My_assistant Commands\n"
        "- /ping : Dispatch ချိတ်ဆက်မှု စစ်ရန်\n"
        "- /tasks : Supabase task စာရင်း ကြည့်ရန်\n"
        "- /news <topic> : သတင်း/အကျဉ်းချုပ် မေးရန်\n"
        "- /ask <prompt> : AI ကို တိုက်ရိုက်မေးရန်\n"
        "- /sports : Sports Worker workflow အခြေအနေ ကြည့်ရန်"
    )


def main() -> None:
    token = env_str("TELEGRAM_BOT_TOKEN")
    admin_id = env_str("ADMIN_USER_ID")
    raw_payload = env_str("PAYLOAD_JSON", "{}")
    manual_text = env_str("MANUAL_TEXT")

    try:
        payload = json.loads(raw_payload) if raw_payload else {}
    except json.JSONDecodeError:
        payload = {}

    chat_id = payload.get("chat_id") or admin_id
    user_id = str(payload.get("user_id") or admin_id)
    text = (payload.get("text") or manual_text or "/menu").strip()

    if admin_id and user_id != admin_id:
        print(f"Ignored unauthorized user_id={user_id}")
        return

    cmd_lower = text.lower()

    if cmd_lower == "/ping":
        reply = "pong — GitHub Actions dispatch ok."
    elif cmd_lower in ("/menu", "/help", "/start"):
        reply = menu_text()
    elif cmd_lower.startswith("/tasks"):
        reply = fetch_tasks_summary()
    elif cmd_lower.startswith("/sports"):
        reply = (
            "⚽ Sports command လက်ခံရရှိပါတယ်။\n"
            "Sports Worker workflow (sports_worker.yml) ကို Actions tab မှာ စစ်ပါ။"
        )
    elif cmd_lower.startswith("/news"):
        topic = text[5:].strip() or "Myanmar and international headlines"
        reply = run_ai_summary(f"Summarize key news about: {topic}")
    elif cmd_lower.startswith("/ask"):
        question = text[4:].strip()
        reply = run_ai_summary(question) if question else "မေးခွန်းထည့်ပါ: /ask <text>"
    else:
        reply = run_ai_summary(text)

    send_telegram(token, chat_id, reply)


if __name__ == "__main__":
    main()
