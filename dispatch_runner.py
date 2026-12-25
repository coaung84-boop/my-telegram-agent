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


def _http_get_json(url: str, headers: dict[str, str]) -> list[dict]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_tasks_summary() -> str:
    supabase_url = env_str("SUPABASE_URL")
    supabase_key = env_str("SUPABASE_KEY")
    if not supabase_url or not supabase_key:
        return "Supabase env မစုံသေးပါ။ (SUPABASE_URL / SUPABASE_KEY စစ်ပါ)"

    base = supabase_url.rstrip("/")
    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Accept": "application/json",
    }

    endpoints = [
        f"{base}/rest/v1/tasks?select=id,title,status&order=id.desc&limit=10",
        f"{base}/rest/v1/tasks?select=*&limit=10",
    ]

    last_err = None
    rows = None
    for ep in endpoints:
        try:
            rows = _http_get_json(ep, headers)
            break
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            last_err = f"HTTP {e.code}: {body[:180]}"
            if e.code != 400:
                break
        except Exception as e:
            last_err = str(e)
            break

    if rows is None:
        return f"Tasks ဖတ်မရပါ: {last_err}"
    if not rows:
        return "Tasks ထဲမှာ လက်ရှိ မှတ်တမ်း မရှိပါ။"

    lines = ["📋 Tasks (Latest 10):"]
    for r in rows:
        title = r.get("title") or r.get("text") or r.get("name") or r.get("id")
        status = r.get("status", "open")
        lines.append(f"- [{status}] {title}")
    return "\n".join(lines)


def trigger_sports_workflow() -> str:
    gh_token = env_str("GH_PAT") or env_str("GITHUB_TOKEN")
    gh_repo = env_str("GITHUB_REPOSITORY") or "coaung84-boop/my-telegram-agent"
    if not gh_token:
        return "Sports trigger မရပါ: GH_PAT secret မရှိပါ။"

    url = (
        f"https://api.github.com/repos/{gh_repo}"
        "/actions/workflows/sports_worker.yml/dispatches"
    )
    payload = json.dumps({"ref": "main"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        return "✅ Sports Worker (sports_worker.yml) စတင်ခိုင်းလိုက်ပါပြီ။ Actions မှာ ကြည့်ပါ။"
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return f"❌ Sports trigger fail (HTTP {e.code}): {body[:180]}"
    except Exception as e:
        return f"❌ Sports trigger error: {e}"


def run_ai_summary(prompt: str) -> str:
    api_key = env_str("OPENROUTER_API_KEY")
    if not api_key:
        return "OPENROUTER_API_KEY မထည့်ရသေးပါ။"

    body = json.dumps(
        {
            "model": "openrouter/free",
            "messages": [
                {"role": "system", "content": "Reply concisely in Burmese."},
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
        "- /sports : Sports Worker workflow ခေါ်ရန်"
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
        reply = trigger_sports_workflow()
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
