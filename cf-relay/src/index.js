import { DurableObject } from "cloudflare:workers";

const HOP_BY_HOP_REQ = new Set([
  "host",
  "connection",
  "content-length",
  "transfer-encoding",
  "upgrade",
  "keep-alive",
  "te",
  "trailer",
  "proxy-authorization",
  "proxy-authenticate",
]);

const HOP_BY_HOP_RES = new Set([
  "transfer-encoding",
  "content-length",
  "connection",
  "keep-alive",
]);

const CHUNK_SIZE = 256 * 1024;

function uint8ToBase64(bytes) {
  let binary = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    const slice = bytes.subarray(i, i + step);
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

function base64ToUint8(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    out[i] = bin.charCodeAt(i);
  }
  return out;
}

function concatUint8(chunks) {
  let total = 0;
  for (const c of chunks) total += c.length;
  const out = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    out.set(c, offset);
    offset += c.length;
  }
  return out;
}

function formatTehranTime() {
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Tehran",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date());
}

export class RelayHub extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.originWs = null;
    this.pending = new Map();
    this.lastHeartbeat = 0;
  }

  async sendTelegramStatus(text, withWebAppButton = false) {
    const token = this.env.TELEGRAM_BOT_TOKEN;
    const rawAdmins = String(this.env.ADMIN_TELEGRAM_ID || "");
    const adminIds = rawAdmins
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    if (!token || !adminIds.length) return;

    const basePayload = {
      text,
      parse_mode: "HTML",
    };

    if (withWebAppButton) {
      const publicUrl = await this.ctx.storage.get("publicUrl");
      if (publicUrl) {
        basePayload.reply_markup = {
          inline_keyboard: [[{ text: "📱 باز کردن پنل پشتیبانی", web_app: { url: publicUrl } }]],
        };
      }
    }

    for (const chatId of adminIds) {
      try {
        await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ...basePayload, chat_id: chatId }),
        });
      } catch (_) {}
    }
  }

  async alarm() {
    if (this.originWs && this.originWs.readyState === 1) {
      if (Date.now() - (this.lastHeartbeat || 0) < 75000) {
        await this.ctx.storage.setAlarm(Date.now() + 90000);
        return;
      }
      try {
        this.originWs.close(1001, "Heartbeat timeout");
      } catch (_) {}
      this.originWs = null;
      for (const [id, entry] of this.pending.entries()) {
        clearTimeout(entry.timer);
        entry.resolve(new Response("Origin disconnected", { status: 502 }));
        this.pending.delete(id);
      }
    }

    const wasOnline = Boolean(await this.ctx.storage.get("isOnline"));
    if (wasOnline) {
      await this.ctx.storage.put("isOnline", false);
      await this.sendTelegramStatus(
        `🔴 <b>ربات پشتیبانی آفلاین شد!</b>\n🕒 ساعت: <code>${formatTehranTime()}</code>\nبه محض روشن شدن سیستم و اتصال فیلترشکن، خودکار آنلاین می‌شود.`,
        false
      );
    }
  }

  async fetch(request) {
    const url = new URL(request.url);

    if (url.pathname === "/_tunnel") {
      const secret = request.headers.get("X-Relay-Secret") || url.searchParams.get("secret") || "";
      if (!this.env.RELAY_SECRET || secret !== this.env.RELAY_SECRET) {
        return new Response("Forbidden", { status: 403 });
      }
      if (request.headers.get("Upgrade") !== "websocket") {
        return new Response("Expected WebSocket", { status: 426 });
      }

      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      server.accept();

      const prevWs = this.originWs;
      this.originWs = server;
      if (prevWs) {
        try {
          prevWs.close(1000, "Replaced by newer origin connection");
        } catch (_) {}
      }

      const publicUrl = `https://${url.host}`;
      await this.ctx.storage.put("publicUrl", publicUrl);
      this.lastHeartbeat = Date.now();
      await this.ctx.storage.setAlarm(Date.now() + 90000);

      const wasOnline = Boolean(await this.ctx.storage.get("isOnline"));
      if (!wasOnline) {
        await this.ctx.storage.put("isOnline", true);
        await this.sendTelegramStatus(
          `🟢 <b>ربات پشتیبانی آنلاین شد!</b>\n🕒 ساعت: <code>${formatTehranTime()}</code>\nهمه سرویس‌ها و پنل وب‌اپ آماده هستند.`,
          true
        );
      }

      server.addEventListener("message", async (event) => {
        try {
          const msg = JSON.parse(typeof event.data === "string" ? event.data : "{}");
          if (msg.type === "ping") {
            if (this.originWs && this.originWs !== server) {
              try {
                server.close(1000, "Superseded");
              } catch (_) {}
              return;
            }
            if (!this.originWs && server.readyState === 1) {
              this.originWs = server;
              const wasOnline = Boolean(await this.ctx.storage.get("isOnline"));
              if (!wasOnline) {
                await this.ctx.storage.put("isOnline", true);
                await this.sendTelegramStatus(
                  `🟢 <b>ربات پشتیبانی آنلاین شد!</b>\n🕒 ساعت: <code>${formatTehranTime()}</code>\nهمه سرویس‌ها و پنل وب‌اپ آماده هستند.`,
                  true
                );
              }
            }
            this.lastHeartbeat = Date.now();
            server.send(JSON.stringify({ type: "pong", active: this.originWs === server }));
            this.ctx.storage.setAlarm(Date.now() + 90000).catch(() => {});
            return;
          }
          const entry = this.pending.get(msg.id);
          if (!entry) return;

          if (msg.type === "res_start") {
            entry.status = msg.status || 200;
            entry.headers = msg.headers || [];
            entry.chunks = [];
          } else if (msg.type === "res_chunk") {
            if (msg.data) {
              entry.chunks.push(base64ToUint8(msg.data));
            }
          } else if (msg.type === "res_end") {
            clearTimeout(entry.timer);
            this.pending.delete(msg.id);
            const body = concatUint8(entry.chunks);
            const outHeaders = new Headers();
            for (const [k, v] of entry.headers) {
              if (!HOP_BY_HOP_RES.has(String(k).toLowerCase())) {
                outHeaders.append(k, v);
              }
            }
            entry.resolve(new Response(body, { status: entry.status, headers: outHeaders }));
          } else if (msg.type === "res_error") {
            clearTimeout(entry.timer);
            this.pending.delete(msg.id);
            entry.resolve(new Response(msg.message || "Origin error", { status: 502 }));
          }
        } catch (err) {
          // ignore malformed frames
        }
      });

      const cleanup = () => {
        if (this.originWs === server) {
          this.originWs = null;
          for (const [id, entry] of this.pending.entries()) {
            clearTimeout(entry.timer);
            entry.resolve(new Response("Origin disconnected", { status: 502 }));
            this.pending.delete(id);
          }
          this.ctx.storage.setAlarm(Date.now() + 20000).catch(() => {});
        }
      };

      server.addEventListener("close", cleanup);
      server.addEventListener("error", cleanup);

      return new Response(null, { status: 101, webSocket: client });
    }

    if (!this.originWs || this.originWs.readyState !== 1) {
      const accept = request.headers.get("accept") || "";
      if (accept.includes("text/html")) {
        return new Response(
          `<!doctype html><html lang="fa" dir="rtl"><body style="font-family:sans-serif;background:#0f141b;color:#eee;padding:24px;text-align:center"><h2>⚠️ ایجنت پشتیبانی آفلاین است</h2><p>لطفاً مطمئن شوید برنامه روی کامپیوتر در حال اجراست و دوباره تلاش کنید.</p></body></html>`,
          { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } }
        );
      }
      return Response.json({ error: "Agent offline" }, { status: 503 });
    }

    const id = crypto.randomUUID();
    const reqHeaders = [];
    for (const [k, v] of request.headers.entries()) {
      const kl = k.toLowerCase();
      if (HOP_BY_HOP_REQ.has(kl) || kl.startsWith("cf-") || kl.startsWith("x-forwarded-")) {
        continue;
      }
      reqHeaders.push([k, v]);
    }

    const bodyBuf = new Uint8Array(await request.arrayBuffer());

    const responsePromise = new Promise((resolve) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        resolve(new Response("Gateway Timeout", { status: 504 }));
      }, 90000);
      this.pending.set(id, { resolve, timer, status: 200, headers: [], chunks: [] });
    });

    try {
      this.originWs.send(
        JSON.stringify({
          type: "req_start",
          id,
          method: request.method,
          path: url.pathname + url.search,
          headers: reqHeaders,
        })
      );

      for (let off = 0; off < bodyBuf.length; off += CHUNK_SIZE) {
        const slice = bodyBuf.subarray(off, off + CHUNK_SIZE);
        this.originWs.send(
          JSON.stringify({
            type: "req_chunk",
            id,
            data: uint8ToBase64(slice),
          })
        );
      }

      this.originWs.send(JSON.stringify({ type: "req_end", id }));
    } catch (err) {
      const entry = this.pending.get(id);
      if (entry) {
        clearTimeout(entry.timer);
        this.pending.delete(id);
      }
      return new Response("Relay send failed", { status: 502 });
    }

    return responsePromise;
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname.startsWith("/_gemini/")) {
      const secret = request.headers.get("X-Relay-Secret") || "";
      if (!env.RELAY_SECRET || secret !== env.RELAY_SECRET) {
        return new Response("Forbidden", { status: 403 });
      }
      const targetPath = url.pathname.slice("/_gemini".length) || "/";
      const targetUrl = `https://generativelanguage.googleapis.com${targetPath}${url.search}`;
      const outHeaders = new Headers();
      for (const [k, v] of request.headers.entries()) {
        const kl = k.toLowerCase();
        if (
          HOP_BY_HOP_REQ.has(kl) ||
          kl === "x-relay-secret" ||
          kl.startsWith("cf-") ||
          kl.startsWith("x-forwarded-")
        ) {
          continue;
        }
        outHeaders.append(k, v);
      }
      const hasBody = request.method !== "GET" && request.method !== "HEAD";
      const resp = await fetch(targetUrl, {
        method: request.method,
        headers: outHeaders,
        body: hasBody ? request.body : undefined,
      });
      const resHeaders = new Headers(resp.headers);
      for (const h of HOP_BY_HOP_RES) resHeaders.delete(h);
      return new Response(resp.body, {
        status: resp.status,
        statusText: resp.statusText,
        headers: resHeaders,
      });
    }
    const stub = env.RELAY_DO.get(env.RELAY_DO.idFromName("main"));
    return stub.fetch(request);
  },
};
