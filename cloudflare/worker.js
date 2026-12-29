export default {
  async fetch(request, env, ctx) {
    if (request.method !== "POST") {
      return new Response("OK", { status: 200 });
    }

    try {
      const secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
      if (env.TELEGRAM_WEBHOOK_SECRET && secret !== env.TELEGRAM_WEBHOOK_SECRET) {
        return new Response("Forbidden", { status: 403 });
      }

      const update = await request.json();
      const updateId = update?.update_id;

      // Duplicate update_id ဖြတ်ခြင်း (Cloudflare edge cache)
      if (updateId !== undefined && updateId !== null) {
        const cache = caches.default;
        const cacheKey = new Request(
          `https://dedup.internal/tg-update/${updateId}`,
          { method: "GET" }
        );

        const cached = await cache.match(cacheKey);
        if (cached) {
          return new Response(JSON.stringify({ ok: true, dedup: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }

        ctx.waitUntil(
          cache.put(
            cacheKey,
            new Response("1", {
              headers: { "Cache-Control": "public, max-age=86400" },
            })
          )
        );
      }

      const repo = (env.GITHUB_REPO || "").trim();
      const token = (env.GITHUB_TOKEN || "").trim();
      if (!repo || !token) {
        console.error("MISSING_GITHUB_ENV", { hasRepo: Boolean(repo), hasToken: Boolean(token) });
        return new Response(JSON.stringify({ ok: false, error: "missing_github_env" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }

      // 1) Inline button callback_query forwarding
      const cq = update.callback_query;
      if (cq) {
        const cqUserId = cq?.from?.id;
        const cqChatId = cq?.message?.chat?.id ?? env.ADMIN_USER_ID;
        const cqData = (cq?.data || "").trim();

        if (!cqData || String(cqUserId) !== String(env.ADMIN_USER_ID)) {
          return new Response(JSON.stringify({ ok: true, ignored: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }

        const ghResp = await fetch(
          `https://api.github.com/repos/${repo}/dispatches`,
          {
            method: "POST",
            headers: {
              Authorization: `Bearer ${token}`,
              Accept: "application/vnd.github+json",
              "Content-Type": "application/json",
              "User-Agent": "thinzar-cf-webhook",
            },
            body: JSON.stringify({
              event_type: "telegram_command",
              client_payload: {
                update_id: updateId,
                chat_id: cqChatId,
                user_id: cqUserId,
                text: cqData,
                callback_query: cq,
              },
            }),
          }
        );

        const body = await ghResp.text();
        if (!ghResp.ok) {
          console.error("GH_DISPATCH_FAIL_CB", ghResp.status, body);
          return new Response(body || "Dispatch failed", { status: 502 });
        }

        return new Response(JSON.stringify({ ok: true, dispatched: true, kind: "callback" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }

      // 2) Normal message forwarding (PRIVATE chat only; groups are read-only)
      const msg = update.message;
      const chatType = (msg?.chat?.type || "").toLowerCase();
      const chatId = msg?.chat?.id;
      const userId = msg?.from?.id;
      const text = (msg?.text || "").trim();

      if (chatType !== "private" || !chatId || !text || String(userId) !== String(env.ADMIN_USER_ID)) {
        return new Response(JSON.stringify({ ok: true, ignored: true, reason: "group_or_non_private" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }

      const ghResp = await fetch(
        `https://api.github.com/repos/${repo}/dispatches`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${token}`,
            Accept: "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "thinzar-cf-webhook",
          },
          body: JSON.stringify({
            event_type: "telegram_command",
            client_payload: {
              update_id: updateId,
              chat_id: chatId,
              chat_type: chatType,
              user_id: userId,
              text,
            },
          }),
        }
      );
      const body = await ghResp.text();
      if (!ghResp.ok) {
        console.error("GH_DISPATCH_FAIL", ghResp.status, body);
        return new Response(body || "Dispatch failed", { status: 502 });
      }

      return new Response(JSON.stringify({ ok: true, dispatched: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    } catch (err) {
      console.error("WORKER_CRASH", err?.stack || String(err));
      return new Response(JSON.stringify({ ok: false, error: "worker_error" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
  },
};
