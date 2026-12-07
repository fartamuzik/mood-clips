// Будильник и сторож для клип-бота (Cloudflare Worker).
// Раз в минуту:
//  • есть новое сообщение боту в Telegram → запускает бота (GitHub Actions);
//  • подошло время, которое бот сам записал в queue.json (wake_at: сборка клипов,
//    проверка Instagram, вечерние видео для TikTok) → запускает бота;
//  • бот давно не запускался или падает → пишет тебе в Telegram (не чаще раза в 6 часов).
// Сам сообщения не обрабатывает и не трогает.
//
// Переменные (Settings → Variables and Secrets):
//   TG_TOKEN — токен бота от BotFather (Secret)
//   GH_TOKEN — токен GitHub с правом Actions: Read and write (Secret)
//   GH_REPO  — ник/репозиторий, например  fartamuzik/mood-clips  (Text)
// Триггер (Settings → Triggers → Cron): * * * * *

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(check(env).then((r) => console.log(r)));
  },
  // Открой адрес воркера в браузере — увидишь, что он видит прямо сейчас.
  async fetch(request, env) {
    return new Response(await check(env), {
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};

async function check(env) {
  const need = ["TG_TOKEN", "GH_TOKEN", "GH_REPO"].filter((k) => !env[k]);
  if (need.length) return "Не заданы переменные: " + need.join(", ");

  const repo = env.GH_REPO.trim()
    .replace(/^https?:\/\/github\.com\//, "")
    .replace(/\.git$/, "")
    .replace(/\/+$/, "");
  const branch = env.GH_BRANCH || "main";
  const wf = env.GH_WORKFLOW || "clips.yml";
  const gh = {
    Authorization: `Bearer ${env.GH_TOKEN.trim()}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "clip-bot-trigger",
  };
  const now = Date.now();

  // 1) зачем будить: новое сообщение или время по плану
  const tg = await fetch(
    `https://api.telegram.org/bot${env.TG_TOKEN.trim()}/getUpdates?timeout=0&limit=1`
  );
  const tj = await tg.json().catch(() => ({}));
  if (!tj.ok) return "Telegram: " + (tj.description || tg.status);
  const q = await queue(repo, branch);
  const wake = q && q.wake_at ? Date.parse(q.wake_at) : null;
  let reason = "";
  if (tj.result && tj.result.length) reason = "Есть новое сообщение";
  else if (wake && now >= wake) reason = "Подошло время по плану (" + q.wake_at + ")";

  // 2) что с ботом сейчас
  const runs = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/${wf}/runs?per_page=10`,
    { headers: gh }
  );
  const rj = await runs.json().catch(() => ({}));
  if (!runs.ok) return `GitHub (список запусков): ${runs.status} ${rj.message || ""}`;
  const list = rj.workflow_runs || [];
  const lastOk = list.find((r) => r.status === "completed" && r.conclusion === "success");
  const sinceOk = lastOk ? (now - Date.parse(lastOk.updated_at)) / 3600000 : 999;
  const failedInRow = list.filter((r) => r.status === "completed").slice(0, 3)
    .every((r) => r.conclusion === "failure") && list.length >= 3;

  // 3) сторож: бот не отрабатывает больше 8 часов или три запуска подряд упали
  const d = new Date(now);
  if ((sinceOk > 8 || failedInRow) && d.getUTCMinutes() === 0 && d.getUTCHours() % 6 === 3 && q && q.chat) {
    const why = failedInRow
      ? "последние запуски бота падают"
      : `бот не отрабатывал ${Math.round(sinceOk)} ч`;
    await fetch(`https://api.telegram.org/bot${env.TG_TOKEN.trim()}/sendMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chat_id: q.chat,
        text: `⚠️ Сторож: ${why}. Открой github.com/${repo}/actions — если там жёлтая плашка ` +
          "«workflows disabled», нажми Enable; если запуски красные — перешли текст ошибки в чат с Claude.",
      }),
    });
  }
  if (!reason && sinceOk > 3) reason = "Бот давно не запускался — проверяю";
  if (!reason) return "Новых сообщений нет" + (wake ? ", по плану бот нужен в " + q.wake_at : "");

  // 4) не запускать второй раз, пока первый идёт
  for (const r of list.slice(0, 5)) {
    if (r.status !== "completed") return `${reason}, но бот уже работает (${r.status}) — жду`;
    const age = now - Date.parse(r.created_at);
    if (age < 90 * 1000) return `${reason}, но бот запускался меньше 1,5 минут назад — жду`;
    if (!(tj.result && tj.result.length) && age < 8 * 60 * 1000)
      return `${reason}, бот запускался ${Math.round(age / 60000)} мин назад — жду`;
  }

  const run = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/${wf}/dispatches`,
    {
      method: "POST",
      headers: { ...gh, "Content-Type": "application/json" },
      body: JSON.stringify({ ref: branch }),
    }
  );
  if (run.status === 204) return reason + " — запустил бота";
  return `GitHub (запуск): ${run.status} ${await run.text()}`;
}

// queue.json из репозитория: когда бот просил разбудить его и куда писать.
async function queue(repo, branch) {
  try {
    const r = await fetch(
      `https://raw.githubusercontent.com/${repo}/${branch}/queue.json?t=${Date.now()}`,
      { cf: { cacheTtl: 0 } }
    );
    if (!r.ok) return null;
    return await r.json();
  } catch (e) {
    return null;
  }
}
