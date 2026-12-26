// Watches the comments of @tech_nuggetz and answers within seconds: whoever comments a Reel's word
// gets the project link by DM, and a public reply that says so. Word and project come from the
// caption, so new Reels work without any setup. Logs never contain names, texts or ids.
import {DurableObject} from 'cloudflare:workers';

const EVERY = 10_000;
const RETRY = 2000; // after a dropped connection
const AFTER_ERROR = 5 * 60_000; // token, permission and rate problems do not go away in seconds
const SWEEP_EVERY = 30; // checks between two looks at all Reels instead of the newest 25
const REPLY_WINDOW = (7 * 24 - 1) * 3600_000; // Instagram refuses a private reply after 7 days
const MAX_SENDS = 15; // per check: the free plan allows 50 requests at a time
const STOP_CODES = [3, 4, 10, 17, 32, 190, 200, 613];
// Several wordings, because the same reply again and again looks like spam
const PUBLIC_REPLIES = [
  'Sent! Check your DMs 📩 (it may be in Message Requests)',
  'Just sent you the link 🙌 Look in your DMs or Message Requests',
  'Done ✅ The link is in your DMs. Not there? Check Message Requests',
  "It's in your DMs now 🚀 Have a look in Message Requests too",
];

class GraphError extends Error {
  constructor(error) {
    super(`${error.type} code=${error.code} subcode=${error.error_subcode}`);
    this.code = error.code;
  }
}

// The word and the project of a Reel, or null
export const readCaption = (caption = '') => {
  const keyword = caption.match(/Comment\s+["“]([A-Za-z0-9]+)["”]/);
  const repo = caption.match(/⭐\s*([\w.-]+\/[\w.-]+)\s+on GitHub/);
  return keyword && repo ? {keyword: keyword[1], repo: repo[1]} : null;
};

// The word counts anywhere and in any case: "Cube", "cube please", "#CUBE!"
export const asksForLink = (text, keyword) =>
  new RegExp(`(?<![\\p{L}\\p{N}_])${keyword}(?![\\p{L}\\p{N}_])`, 'iu').test(text ?? '');

export class CommentWatcher extends DurableObject {
  async start() {
    if ((await this.ctx.storage.getAlarm()) === null) await this.ctx.storage.setAlarm(Date.now());
  }

  async alarm() {
    const began = Date.now();
    // Set first, so that a crash cannot end the chain
    await this.ctx.storage.setAlarm(began + AFTER_ERROR);
    try {
      await this.check();
      await this.ctx.storage.setAlarm(Math.max(Date.now() + 1000, began + EVERY));
    } catch (error) {
      const stop = error instanceof GraphError && STOP_CODES.includes(error.code);
      console.error(`Check failed: ${error instanceof GraphError ? error.message : error.name}`);
      await this.ctx.storage.setAlarm(Date.now() + (stop ? AFTER_ERROR : RETRY));
    }
  }

  async graph(method, path, params) {
    const url = new URL(`${this.env.GRAPH_URL}/${path}`);
    const options = {method, headers: {Authorization: `Bearer ${this.env.IG_ACCESS_TOKEN}`}, signal: AbortSignal.timeout(15_000)};
    if (method === 'GET') {
      for (const [key, value] of Object.entries(params)) url.searchParams.set(key, value);
    } else {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(params);
    }
    const data = await (await fetch(url, options)).json();
    if (data.error) throw new GraphError(data.error);
    return data;
  }

  async findRequests(all) {
    const wanted = [];
    let after;
    do {
      const page = await this.graph('GET', `${this.env.IG_USER_ID}/media`, {
        limit: 25,
        fields: `caption,comments.limit(${all ? 50 : 20}){id,text,timestamp,from}`,
        ...(after && {after}),
      });
      for (const {caption, comments} of page.data) {
        const reel = readCaption(caption);
        for (const {id, text, timestamp, from} of (reel && comments?.data) || []) {
          const age = Date.now() - Date.parse(timestamp.replace(/([+-]\d\d)(\d\d)$/, '$1:$2'));
          if (from?.id !== this.env.IG_USER_ID && age < REPLY_WINDOW && asksForLink(text, reel.keyword)) wanted.push({id, repo: reel.repo});
        }
      }
      after = all && page.paging?.next && page.paging.cursors?.after;
    } while (after);
    return wanted;
  }

  async check() {
    if (!this.env.IG_USER_ID || !this.env.IG_ACCESS_TOKEN) return; // the secrets arrive just after the first deploy
    this.checks = (this.checks ?? 0) + 1;
    const all = this.checks % SWEEP_EVERY === 1;
    if (all) await this.forgetOld();
    let sent = 0;
    let refused = 0;
    let replied = 0;
    for (const {id, repo} of await this.findRequests(all)) {
      if (sent + refused === MAX_SENDS) break; // the rest is found again by the next check
      if (await this.ctx.storage.get(id)) continue;
      try {
        await this.graph('POST', `${this.env.IG_USER_ID}/messages`, {
          recipient: {comment_id: id},
          message: {text: `Here's the link you asked for: https://github.com/${repo}`},
        });
      } catch (error) {
        if (!(error instanceof GraphError) || STOP_CODES.includes(error.code)) throw error;
        refused += 1; // this comment only, e.g. already answered or DMs closed
        await this.ctx.storage.put(id, Date.now());
        continue;
      }
      sent += 1;
      await this.ctx.storage.put(id, Date.now());
      try {
        await this.graph('POST', `${id}/replies`, {message: PUBLIC_REPLIES[Math.floor(Math.random() * PUBLIC_REPLIES.length)]});
        replied += 1;
      } catch (error) {
        console.error(`No public reply: ${error instanceof GraphError ? error.message : error.name}`);
      }
    }
    if (sent + refused) console.log(`${sent} DMs sent, ${replied} public replies, ${refused} not deliverable`);
  }

  async forgetOld() {
    const old = [...(await this.ctx.storage.list())].filter(([, at]) => at < Date.now() - 8 * 24 * 3600_000).map(([id]) => id);
    for (let i = 0; i < old.length; i += 128) await this.ctx.storage.delete(old.slice(i, i + 128));
  }
}

export default {
  // Runs every minute, only to start the watcher and to restart it should it ever stop
  async scheduled(event, env) {
    await env.WATCHER.get(env.WATCHER.idFromName('tech_nuggetz')).start();
  },
};
