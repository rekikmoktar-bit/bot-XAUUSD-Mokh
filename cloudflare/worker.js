// Boutons rapides : Telegram appelle ce Worker dès que tu cliques. Il met la réponse en attente
// (le bot la lit à son passage suivant) puis coche le bouton ✅. Aucun message n'est envoyé.
import { DurableObject } from "cloudflare:workers";

export class Boite extends DurableObject {
  async ajouter(u) {
    await this.ctx.storage.put("u" + String(u.update_id).padStart(16, "0"), u);
  }
  // Comme getUpdates : « offset » confirme (et efface) tout ce qui est avant.
  async lire(offset) {
    const tout = await this.ctx.storage.list({ limit: 100 + 128 });
    const vieux = [], reste = [];
    for (const [k, u] of tout) (u.update_id < offset ? vieux : reste).push(u.update_id < offset ? k : u);
    if (vieux.length) await this.ctx.storage.delete(vieux.slice(0, 128));
    return reste.slice(0, 100);
  }
}

async function cle(usage, token) {
  const h = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(usage + ":" + token));
  return [...new Uint8Array(h)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function telegram(env, methode, params) {
  const base = env.TELEGRAM_API || "https://api.telegram.org";
  return fetch(`${base}/bot${env.TELEGRAM_TOKEN}/${methode}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(params),
  });
}

async function cocher(env, cq) {
  await telegram(env, "answerCallbackQuery", { callback_query_id: cq.id }); // arrête le chargement, sans texte
  const rangees = cq.message.reply_markup?.inline_keyboard;
  if (!rangees) return;
  const clavier = rangees.map((r) => r.map((b) => ({
    ...b, text: (b.callback_data === cq.data ? "✅ " : "") + b.text.replace(/^✅ /, ""),
  })));
  await telegram(env, "editMessageReplyMarkup", {
    chat_id: cq.message.chat.id, message_id: cq.message.message_id, reply_markup: { inline_keyboard: clavier },
  });
}

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    const token = (env.TELEGRAM_TOKEN || "").trim();
    if (!token) return new Response("TELEGRAM_TOKEN manquant", { status: 500 });
    const boite = env.BOITE.get(env.BOITE.idFromName("bot"));

    if (url.pathname === "/telegram" && req.method === "POST") {
      if (req.headers.get("x-telegram-bot-api-secret-token") !== await cle("webhook", token))
        return new Response("interdit", { status: 403 });
      const u = await req.json();
      const cq = u.callback_query;
      const chat = String((cq ? cq.message : u.message)?.chat?.id);
      if (chat !== String(env.TELEGRAM_CHAT_ID).trim()) return new Response("ok"); // seulement toi
      await boite.ajouter(u); // d'abord enregistrer : un ✅ veut dire « réponse gardée »
      if (cq) ctx.waitUntil(cocher(env, cq));
      return new Response("ok");
    }

    if (url.pathname === "/updates") {
      if (req.headers.get("authorization") !== "Bearer " + await cle("lecture", token))
        return new Response("interdit", { status: 403 });
      return Response.json({ ok: true, result: await boite.lire(Number(url.searchParams.get("offset")) || 0) });
    }

    return new Response("Boutons rapides : en ligne");
  },
};
