/**
 * Cloudflare Worker (Free Plan compatible):
 * 24/7 Clip Gallery + R2 Range Streaming + Sync Upload + URL Job Queue + Postiz OAuth & Publisher Proxy.
 */

const SAFE_SEGMENT_RE = /^[A-Za-z0-9._-]+$/;
const POSTIZ_TOKEN_R2_KEY = "config/postiz_token.json";

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

function logEvent(level, event, details = {}) {
  const payload = JSON.stringify({
    level,
    event,
    ts: new Date().toISOString(),
    ...details,
  });
  if (level === "error") {
    console.error(payload);
  } else {
    console.log(payload);
  }
}

async function constantTimeEqual(provided, expected) {
  if (!provided || !expected) {
    return false;
  }
  const encoder = new TextEncoder();
  const [providedHash, expectedHash] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(provided)),
    crypto.subtle.digest("SHA-256", encoder.encode(expected)),
  ]);
  return crypto.subtle.timingSafeEqual(providedHash, expectedHash);
}

async function verifyBearerToken(request, expectedToken) {
  if (!expectedToken) {
    return false;
  }
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) {
    return false;
  }
  return constantTimeEqual(auth.slice(7).trim(), expectedToken);
}

function isSafeSegment(value) {
  return Boolean(value && SAFE_SEGMENT_RE.test(value) && !value.includes(".."));
}

function isValidHttpUrl(raw) {
  try {
    const parsed = new URL(String(raw || "").trim());
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function parseCookies(cookieHeader) {
  const cookies = {};
  for (const part of String(cookieHeader || "").split(";")) {
    const idx = part.indexOf("=");
    if (idx > 0) {
      cookies[part.slice(0, idx).trim()] = decodeURIComponent(part.slice(idx + 1).trim());
    }
  }
  return cookies;
}

async function resolvePostizToken(env) {
  if (env.POSTIZ_API_KEY) {
    return env.POSTIZ_API_KEY;
  }
  const obj = await env.CLIPS_BUCKET.get(POSTIZ_TOKEN_R2_KEY);
  if (!obj) {
    return null;
  }
  const stored = await obj.json().catch(() => null);
  return stored?.access_token || null;
}

async function triggerGitHubDispatch(env, job) {
  if (!env.GITHUB_TOKEN || !env.GITHUB_REPO) {
    return { triggered: false, reason: "not_configured" };
  }
  const workflow = env.GITHUB_WORKFLOW || "clip-to-cloudflare.yml";
  const ref = env.GITHUB_REF || "main";
  const endpoint =
    "https://api.github.com/repos/" +
    env.GITHUB_REPO +
    "/actions/workflows/" +
    encodeURIComponent(workflow) +
    "/dispatches";

  const resp = await fetch(endpoint, {
    method: "POST",
    headers: {
      Authorization: "Bearer " + env.GITHUB_TOKEN,
      Accept: "application/vnd.github+json",
      "User-Agent": "clipping-pipeline-worker",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      ref,
      inputs: {
        video_url: job.url,
        max_clips: String(job.max_clips),
        min_duration: String(job.min_duration),
        max_duration: String(job.max_duration),
        whisper_model: job.whisper_model,
        resize_mode: job.resize_mode,
        postiz_action: job.postiz_action,
        job_id: job.job_id,
      },
    }),
  });
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error("GitHub dispatch failed (" + resp.status + "): " + errText.slice(0, 200));
  }
  return { triggered: true };
}

async function streamUploadToPostiz(postizBaseUrl, apiKey, filename, r2Object) {
  const boundary = "----ClipPipelineBoundary" + crypto.randomUUID().replace(/-/g, "");
  const encoder = new TextEncoder();
  const headerBytes = encoder.encode(
    "--" + boundary + "\r\n" +
      'Content-Disposition: form-data; name="file"; filename="' + filename + '"\r\n' +
      "Content-Type: video/mp4\r\n\r\n"
  );
  const footerBytes = encoder.encode("\r\n--" + boundary + "--\r\n");
  const totalBytes = headerBytes.byteLength + r2Object.size + footerBytes.byteLength;

  const { readable, writable } = new FixedLengthStream(totalBytes);
  const writerPromise = (async () => {
    const writer = writable.getWriter();
    await writer.write(headerBytes);
    writer.releaseLock();
    await r2Object.body.pipeTo(writable, { preventClose: true });
    const tailWriter = writable.getWriter();
    await tailWriter.write(footerBytes);
    await tailWriter.close();
  })();

  const uploadPromise = fetch(postizBaseUrl + "/upload", {
    method: "POST",
    headers: {
      Authorization: apiKey,
      "Content-Type": "multipart/form-data; boundary=" + boundary,
      "Content-Length": String(totalBytes),
    },
    body: readable,
  });

  const [, resp] = await Promise.all([writerPromise, uploadPromise]);
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error("Postiz upload failed (" + resp.status + "): " + errText.slice(0, 300));
  }
  return resp.json();
}

function buildCaption(videoTitle, clip) {
  const snippet = String(clip.text || "").replace(/\s+/g, " ").trim();
  if (snippet.length > 180) {
    return snippet.slice(0, 177).trimEnd() + "...\n\n#shorts #clips";
  }
  if (snippet) {
    return snippet + "\n\n#shorts #clips";
  }
  return videoTitle + " (Clip " + clip.index + ")\n\n#shorts #clips";
}

function renderHtml() {
  return [
    '<!DOCTYPE html>',
    '<html lang="en">',
    '<head>',
    '  <meta charset="UTF-8" />',
    '  <meta name="viewport" content="width=device-width, initial-scale=1.0" />',
    '  <title>Clipping Pipeline — Cloudflare R2 Gallery</title>',
    '  <style>',
    '    :root { --bg: #0b0f19; --card: #121826; --border: #1f2937; --text: #f3f4f6; --muted: #9ca3af; --accent: #f97316; --accent-hover: #ea580c; --ok: #10b981; --warn: #f59e0b; --err: #ef4444; }',
    '    * { box-sizing: border-box; }',
    '    body { margin: 0; font-family: Inter, system-ui, sans-serif; background: var(--bg); color: var(--text); }',
    '    .wrap { max-width: 1120px; margin: 0 auto; padding: 24px; }',
    '    header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 24px; border-bottom: 1px solid var(--border); padding-bottom: 16px; }',
    '    h1 { margin: 0; font-size: 1.4rem; }',
    '    .badges { display: flex; flex-wrap: wrap; gap: 8px; font-size: 0.8rem; }',
    '    .badge { padding: 4px 10px; border-radius: 999px; background: var(--card); border: 1px solid var(--border); color: var(--muted); }',
    '    .badge.ok { border-color: rgba(16,185,129,0.4); color: var(--ok); }',
    '    .badge.warn { border-color: rgba(245,158,11,0.4); color: var(--warn); }',
    '    .badge.err { border-color: rgba(239,68,68,0.4); color: var(--err); }',
    '    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 20px; margin-bottom: 20px; }',
    '    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-top: 12px; }',
    '    .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }',
    '    label { display: block; font-size: 0.78rem; color: var(--muted); margin-bottom: 4px; }',
    '    input, select { width: 100%; padding: 9px 12px; border-radius: 8px; border: 1px solid var(--border); background: #0d1320; color: var(--text); font-size: 0.9rem; }',
    '    button, a.btn { background: var(--accent); color: #fff; border: none; border-radius: 8px; padding: 9px 16px; font-weight: 600; cursor: pointer; font-size: 0.9rem; text-decoration: none; display: inline-block; }',
    '    button:hover, a.btn:hover { background: var(--accent-hover); }',
    '    button.secondary, a.btn.secondary { background: #1f2937; }',
    '    .clips-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 16px; margin-top: 14px; }',
    '    .clip-card { background: #0d1320; border: 1px solid var(--border); border-radius: 10px; overflow: hidden; display: flex; flex-direction: column; }',
    '    video { width: 100%; aspect-ratio: 9 / 16; background: #000; display: block; }',
    '    .clip-meta { padding: 12px; font-size: 0.82rem; display: flex; flex-direction: column; gap: 6px; }',
    '    .muted { color: var(--muted); }',
    '    a.dl { color: #93c5fd; text-decoration: none; font-weight: 600; }',
    '    .job-row { padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; margin-top: 8px; display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; background: #0d1320; }',
    '  </style>',
    '</head>',
    '<body>',
    '  <div class="wrap">',
    '    <header>',
    '      <div><h1>Cloudflare Shorts Gallery &amp; Postiz Publisher</h1><div class="muted" style="font-size:0.85rem;">24/7 Cloudflare Workers + R2 • Free Plan</div></div>',
    '      <div class="badges" id="statusBadges"></div>',
    '    </header>',
    '    <section class="card">',
    '      <div class="row">',
    '        <input id="syncKey" type="password" placeholder="Sync / Publish Key (unlocks URL submission &amp; Postiz)" style="flex:1;min-width:240px;" />',
    '        <select id="postizType" style="width:auto;"><option value="draft" selected>Postiz: Draft</option><option value="schedule">Postiz: Schedule</option><option value="now">Postiz: Publish Now</option></select>',
    '        <button class="secondary" onclick="saveKey()">Save Key</button>',
    '        <a class="btn" href="/oauth/connect">Connect Postiz</a>',
    '        <button class="secondary" onclick="loadAll()">Refresh</button>',
    '      </div>',
    '      <div id="channelsBar" class="muted" style="font-size:0.8rem;margin-top:10px;"></div>',
    '    </section>',
    '    <section class="card">',
    '      <h2 style="margin:0 0 10px 0;font-size:1.1rem;">Queue New YouTube / Twitch URL</h2>',
    '      <div>',
    '        <label for="ytUrl">Video URL</label>',
    '        <input id="ytUrl" placeholder="https://www.youtube.com/watch?v=..." />',
    '      </div>',
    '      <div class="grid">',
    '        <div><label for="maxClips">Max Clips</label><input id="maxClips" type="number" value="5" min="1" max="20" /></div>',
    '        <div><label for="minDuration">Min Duration (s)</label><input id="minDuration" type="number" value="15" min="5" max="180" /></div>',
    '        <div><label for="maxDuration">Max Duration (s)</label><input id="maxDuration" type="number" value="60" min="10" max="300" /></div>',
    '        <div><label for="whisperModel">WhisperX Model</label><select id="whisperModel"><option value="tiny" selected>tiny</option><option value="base">base</option><option value="small">small (Hindi/Hinglish)</option><option value="medium">medium</option></select></div>',
    '        <div><label for="resizeMode">9:16 Mode</label><select id="resizeMode"><option value="auto" selected>auto (speaker-track)</option><option value="center">center (FFmpeg crop)</option></select></div>',
    '        <div><label for="jobPostiz">Auto-Postiz</label><select id="jobPostiz"><option value="none" selected>None (save to R2 only)</option><option value="draft">Draft</option><option value="schedule">Schedule</option><option value="now">Publish Now</option></select></div>',
    '      </div>',
    '      <div class="row" style="margin-top:14px;">',
    '        <button onclick="submitUrlJob()">Queue URL for Processing</button>',
    '        <span id="runnerHint" class="muted" style="font-size:0.8rem;"></span>',
    '      </div>',
    '      <div id="jobsList" style="margin-top:12px;"></div>',
    '    </section>',
    '    <section id="videosContainer"></section>',
    '  </div>',
    '  <script>',
    '    var keyInput = document.getElementById("syncKey");',
    '    keyInput.value = localStorage.getItem("cf_sync_key") || "";',
    '    function saveKey() { localStorage.setItem("cf_sync_key", keyInput.value.trim()); loadAll(); }',
    '    function esc(s) { return String(s || "").replace(/[&<>"]/g, function (c) { return {"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;"}[c]; }); }',
    '    async function loadHealth() {',
    '      var res = await fetch("/api/health"); var d = await res.json();',
    '      document.getElementById("statusBadges").innerHTML = \'<span class="badge ok">R2 Bucket: connected</span><span class="badge \' + (d.postiz_configured ? "ok" : "warn") + \'">Postiz: \' + (d.postiz_configured ? "connected" : "click Connect Postiz") + \'</span><span class="badge \' + (d.github_dispatch ? "ok" : "warn") + \'">Runner: \' + (d.github_dispatch ? "GitHub Actions" : "PC Poller (run_worker.ps1)") + "</span>";',
    '      document.getElementById("runnerHint").textContent = d.github_dispatch ? "Jobs trigger GitHub Actions automatically." : "Jobs wait in R2 queue until your PC runs .\\\\run_worker.ps1.";',
    '      var ch = document.getElementById("channelsBar");',
    '      if (d.postiz_configured && keyInput.value.trim()) {',
    '        var cr = await fetch("/api/postiz/channels", { headers: { Authorization: "Bearer " + keyInput.value.trim() } });',
    '        if (cr.ok) {',
    '          var list = await cr.json();',
    '          ch.textContent = "Connected Postiz channels (" + list.length + "): " + list.map(function (i) { return i.name + " [" + i.identifier + "]"; }).join(", ");',
    '        }',
    '      } else {',
    '        ch.textContent = "Enter your Sync Key above to queue URLs, view queue status, or publish clips to Postiz.";',
    '      }',
    '    }',
    '    async function loadJobs() {',
    '      var key = keyInput.value.trim();',
    '      var el = document.getElementById("jobsList");',
    '      if (!key) { el.innerHTML = ""; return; }',
    '      var res = await fetch("/api/jobs", { headers: { Authorization: "Bearer " + key } });',
    '      if (!res.ok) { el.innerHTML = ""; return; }',
    '      var jobs = await res.json();',
    '      if (!jobs.length) { el.innerHTML = \'<div class="muted" style="font-size:0.82rem;">No queued URLs yet.</div>\'; return; }',
    '      el.innerHTML = jobs.slice(0, 8).map(function (j) {',
    '        var cls = j.status === "completed" ? "ok" : (j.status === "failed" ? "err" : "warn");',
    '        return \'<div class="job-row"><div><div><strong>\' + esc(j.url) + \'</strong></div><div class="muted" style="font-size:0.78rem;">Job \' + esc(j.job_id) + \' • \' + esc(j.stage || j.status) + (j.video_id ? " • Video: " + esc(j.video_id) : "") + (j.error ? " • Error: " + esc(j.error) : "") + \'</div></div><span class="badge \' + cls + \'">\' + esc(j.status) + "</span></div>";',
    '      }).join("");',
    '    }',
    '    async function submitUrlJob() {',
    '      var key = keyInput.value.trim();',
    '      if (!key) return alert("Enter and save your Sync Key first.");',
    '      var url = document.getElementById("ytUrl").value.trim();',
    '      if (!url) return alert("Please enter a YouTube or Twitch URL.");',
    '      var res = await fetch("/api/jobs", {',
    '        method: "POST",',
    '        headers: { "Content-Type": "application/json", "Authorization": "Bearer " + key },',
    '        body: JSON.stringify({',
    '          url: url,',
    '          max_clips: Number(document.getElementById("maxClips").value),',
    '          min_duration: Number(document.getElementById("minDuration").value),',
    '          max_duration: Number(document.getElementById("maxDuration").value),',
    '          whisper_model: document.getElementById("whisperModel").value,',
    '          resize_mode: document.getElementById("resizeMode").value,',
    '          postiz_action: document.getElementById("jobPostiz").value',
    '        })',
    '      });',
    '      var data = await res.json().catch(function () { return {}; });',
    '      if (!res.ok) return alert(data.error || "Failed to queue URL");',
    '      document.getElementById("ytUrl").value = "";',
    '      await loadJobs();',
    '    }',
    '    async function loadVideos() {',
    '      var res = await fetch("/api/videos"); var videos = await res.json();',
    '      var el = document.getElementById("videosContainer");',
    '      if (!videos.length) { el.innerHTML = \'<div class="card muted">No clips synced to R2 yet.</div>\'; return; }',
    '      el.innerHTML = videos.map(function (v) {',
    '        var cards = v.clips.map(function (c) {',
    '          return \'<div class="clip-card"><video controls preload="metadata" src="\' + c.media_url + \'"></video><div class="clip-meta"><div><strong>Clip \' + c.index + \'</strong> • \' + Number(c.duration).toFixed(1) + \'s</div><div class="muted">\' + esc(c.resize_method) + \'</div><a class="dl" href="\' + c.media_url + \'" download>Download MP4</a></div></div>\';',
    '        }).join("");',
    '        return \'<div class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;"><div><h2 style="margin:0;font-size:1.1rem;">\' + esc(v.source.title) + \'</h2><div class="muted" style="font-size:0.82rem;">ID: \' + esc(v.source.video_id) + \' • \' + v.clips.length + \' clip(s)</div></div><button onclick="publishVideo(\\\'\' + esc(v.source.video_id) + \'\\\')">Publish to Postiz</button></div><div class="clips-grid">\' + cards + \'</div></div>\';',
    '      }).join("");',
    '    }',
    '    async function publishVideo(videoId) {',
    '      var key = keyInput.value.trim();',
    '      if (!key) return alert("Enter and save your Sync Key first.");',
    '      var postiz_type = document.getElementById("postizType").value;',
    '      var res = await fetch("/api/videos/" + encodeURIComponent(videoId) + "/publish", { method: "POST", headers: { "Content-Type": "application/json", "Authorization": "Bearer " + key }, body: JSON.stringify({ postiz_type: postiz_type }) });',
    '      var data = await res.json().catch(function () { return {}; });',
    '      if (!res.ok) return alert(data.error || "Publish failed");',
    '      alert("Sent " + data.published + " clip(s) to Postiz (" + postiz_type + ")!");',
    '    }',
    '    async function loadAll() { await Promise.all([loadHealth(), loadJobs(), loadVideos()]); }',
    '    loadAll();',
    '    setInterval(function () { loadJobs(); loadVideos(); }, 8000);',
    '  </script>',
    '</body>',
    '</html>',
  ].join("\n");
}

export default {
  async fetch(request, env, ctx) {
    try {
      const url = new URL(request.url);
      const path = url.pathname;
      const postizBase = (env.POSTIZ_BASE_URL || "https://api.postiz.com/public/v1").replace(/\/+$/, "");
      const postizAuthUrl = env.POSTIZ_AUTH_URL || "https://platform.postiz.com/oauth/authorize";
      const postizTokenUrl = env.POSTIZ_TOKEN_URL || "https://api.postiz.com/oauth/token";

      if (request.method === "GET" && path === "/oauth/connect") {
        if (!env.POSTIZ_CLIENT_ID || !env.POSTIZ_CLIENT_SECRET) {
          return jsonResponse({ error: "POSTIZ_CLIENT_ID / POSTIZ_CLIENT_SECRET not configured" }, 400);
        }
        const state = crypto.randomUUID();
        const redirectUri = url.origin + "/";
        const authUrl = new URL(postizAuthUrl);
        authUrl.searchParams.set("client_id", env.POSTIZ_CLIENT_ID);
        authUrl.searchParams.set("response_type", "code");
        authUrl.searchParams.set("redirect_uri", redirectUri);
        authUrl.searchParams.set("state", state);

        return new Response(null, {
          status: 302,
          headers: {
            Location: authUrl.toString(),
            "Set-Cookie": "postiz_oauth_state=" + encodeURIComponent(state) + "; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=600",
          },
        });
      }

      if (request.method === "GET" && path === "/") {
        const oauthError = url.searchParams.get("error");
        if (oauthError) {
          return jsonResponse({ error: "Postiz OAuth error: " + oauthError }, 400);
        }
        const code = url.searchParams.get("code");
        const state = url.searchParams.get("state");
        if (code) {
          const cookies = parseCookies(request.headers.get("Cookie"));
          if (!(await constantTimeEqual(state || "", cookies.postiz_oauth_state || ""))) {
            return jsonResponse({ error: "Invalid OAuth state parameter" }, 400);
          }
          const tokenResp = await fetch(postizTokenUrl, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              grant_type: "authorization_code",
              code,
              client_id: env.POSTIZ_CLIENT_ID,
              client_secret: env.POSTIZ_CLIENT_SECRET,
              redirect_uri: url.origin + "/",
            }),
          });
          const tokenData = await tokenResp.json().catch(() => ({}));
          if (!tokenResp.ok || !tokenData.access_token) {
            logEvent("error", "postiz_oauth_failed", { status: tokenResp.status, body: tokenData });
            return jsonResponse({ error: "Postiz OAuth token exchange failed", details: tokenData }, 400);
          }

          await env.CLIPS_BUCKET.put(
            POSTIZ_TOKEN_R2_KEY,
            JSON.stringify({
              access_token: tokenData.access_token,
              refresh_token: tokenData.refresh_token || null,
              organization_id: tokenData.id || null,
              connected_at: new Date().toISOString(),
            }),
            { httpMetadata: { contentType: "application/json; charset=utf-8" } }
          );
          logEvent("info", "postiz_oauth_connected", { organization_id: tokenData.id || null });

          return new Response(null, {
            status: 302,
            headers: {
              Location: url.origin + "/?connected=1",
              "Set-Cookie": "postiz_oauth_state=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0",
            },
          });
        }

        return new Response(renderHtml(), {
          headers: { "Content-Type": "text/html; charset=utf-8" },
        });
      }

      if (request.method === "GET" && path === "/api/health") {
        const postizToken = await resolvePostizToken(env);
        return jsonResponse({
          status: "ok",
          r2: Boolean(env.CLIPS_BUCKET),
          postiz_configured: Boolean(postizToken),
          oauth_configured: Boolean(env.POSTIZ_CLIENT_ID && env.POSTIZ_CLIENT_SECRET),
          github_dispatch: Boolean(env.GITHUB_TOKEN && env.GITHUB_REPO),
          postiz_base_url: postizBase,
        });
      }

      if (request.method === "GET" && path === "/api/jobs") {
        if (!(await verifyBearerToken(request, env.SYNC_API_KEY))) {
          return jsonResponse({ error: "Unauthorized" }, 401);
        }
        const statusFilter = url.searchParams.get("status");
        const listed = await env.CLIPS_BUCKET.list({ prefix: "jobs/" });
        const keys = listed.objects
          .filter((o) => o.key.endsWith(".json"))
          .sort((a, b) => new Date(b.uploaded) - new Date(a.uploaded))
          .slice(0, 50);

        const jobs = [];
        for (const obj of keys) {
          const item = await env.CLIPS_BUCKET.get(obj.key);
          if (!item) continue;
          const job = await item.json().catch(() => null);
          if (!job) continue;
          if (statusFilter && job.status !== statusFilter) continue;
          jobs.push(job);
        }
        return jsonResponse(jobs);
      }

      if (request.method === "POST" && path === "/api/jobs") {
        if (!(await verifyBearerToken(request, env.SYNC_API_KEY))) {
          return jsonResponse({ error: "Unauthorized" }, 401);
        }
        const body = await request.json().catch(() => ({}));
        if (!isValidHttpUrl(body.url)) {
          return jsonResponse({ error: "A valid http/https video URL is required" }, 400);
        }

        const now = new Date().toISOString();
        const jobId = Date.now().toString(36) + "-" + crypto.randomUUID().slice(0, 8);
        const postizAction = ["none", "draft", "schedule", "now"].includes(body.postiz_action)
          ? body.postiz_action
          : "none";
        const resizeMode = ["auto", "center", "clipsai", "none"].includes(body.resize_mode)
          ? body.resize_mode
          : "auto";
        const whisperModel = ["tiny", "base", "small", "medium"].includes(body.whisper_model)
          ? body.whisper_model
          : "tiny";

        const job = {
          job_id: jobId,
          url: String(body.url).trim(),
          max_clips: Math.max(1, Math.min(20, Number(body.max_clips || 5))),
          min_duration: Math.max(5, Math.min(180, Number(body.min_duration || 15))),
          max_duration: Math.max(10, Math.min(300, Number(body.max_duration || 60))),
          whisper_model: whisperModel,
          resize_mode: resizeMode,
          postiz_action: postizAction,
          status: "queued",
          stage: "waiting_for_worker",
          created_at: now,
          updated_at: now,
          video_id: null,
          error: null,
        };

        try {
          const dispatch = await triggerGitHubDispatch(env, job);
          if (dispatch.triggered) {
            job.status = "dispatched";
            job.stage = "github_actions_triggered";
          }
        } catch (dispatchErr) {
          job.stage = "queued_github_dispatch_failed";
          job.error = dispatchErr?.message || String(dispatchErr);
        }

        await env.CLIPS_BUCKET.put("jobs/" + jobId + ".json", JSON.stringify(job, null, 2), {
          httpMetadata: { contentType: "application/json; charset=utf-8" },
        });
        logEvent("info", "job_queued", { jobId, status: job.status });
        return jsonResponse(job, 202);
      }

      const claimMatch = path.match(/^\/api\/jobs\/([^/]+)\/claim$/);
      if (request.method === "POST" && claimMatch) {
        if (!(await verifyBearerToken(request, env.SYNC_API_KEY))) {
          return jsonResponse({ error: "Unauthorized" }, 401);
        }
        const jobId = decodeURIComponent(claimMatch[1]);
        if (!isSafeSegment(jobId)) return jsonResponse({ error: "Invalid jobId" }, 400);
        const key = "jobs/" + jobId + ".json";
        const obj = await env.CLIPS_BUCKET.get(key);
        if (!obj) return jsonResponse({ error: "Job not found" }, 404);
        const job = await obj.json();
        if (job.status !== "queued" && job.status !== "dispatched") {
          return jsonResponse({ error: "Job already claimed or finished", job }, 409);
        }
        const body = await request.json().catch(() => ({}));
        job.status = "running";
        job.stage = String(body.stage || "processing");
        job.updated_at = new Date().toISOString();
        await env.CLIPS_BUCKET.put(key, JSON.stringify(job, null, 2), {
          httpMetadata: { contentType: "application/json; charset=utf-8" },
        });
        return jsonResponse(job);
      }

      const completeMatch = path.match(/^\/api\/jobs\/([^/]+)\/complete$/);
      if (request.method === "POST" && completeMatch) {
        if (!(await verifyBearerToken(request, env.SYNC_API_KEY))) {
          return jsonResponse({ error: "Unauthorized" }, 401);
        }
        const jobId = decodeURIComponent(completeMatch[1]);
        if (!isSafeSegment(jobId)) return jsonResponse({ error: "Invalid jobId" }, 400);
        const key = "jobs/" + jobId + ".json";
        const obj = await env.CLIPS_BUCKET.get(key);
        if (!obj) return jsonResponse({ error: "Job not found" }, 404);
        const job = await obj.json();
        const body = await request.json().catch(() => ({}));
        job.status = body.status === "failed" ? "failed" : "completed";
        job.stage = String(body.stage || job.status);
        if (body.video_id) job.video_id = String(body.video_id);
        job.error = body.error ? String(body.error) : null;
        job.updated_at = new Date().toISOString();
        await env.CLIPS_BUCKET.put(key, JSON.stringify(job, null, 2), {
          httpMetadata: { contentType: "application/json; charset=utf-8" },
        });
        logEvent("info", "job_updated", { jobId, status: job.status, videoId: job.video_id });
        return jsonResponse(job);
      }

      if (request.method === "GET" && path === "/api/videos") {
        const listed = await env.CLIPS_BUCKET.list({ prefix: "clips/" });
        const manifestKeys = listed.objects
          .filter((obj) => obj.key.endsWith("/manifest.json"))
          .sort((a, b) => new Date(b.uploaded) - new Date(a.uploaded));

        const videos = [];
        for (const obj of manifestKeys) {
          const file = await env.CLIPS_BUCKET.get(obj.key);
          if (!file) continue;
          const manifest = await file.json();
          const vid = manifest?.source?.video_id || obj.key.split("/")[1];
          for (const clip of manifest.clips || []) {
            const name = String(clip.clip_path || "").split(/[/\\]/).pop() || ("clip_" + String(clip.index).padStart(2, "0") + ".mp4");
            clip.media_url = "/media/" + encodeURIComponent(vid) + "/" + encodeURIComponent(name);
          }
          videos.push(manifest);
        }
        return jsonResponse(videos);
      }

      const mediaMatch = path.match(/^\/media\/([^/]+)\/([^/]+)$/);
      if (request.method === "GET" && mediaMatch) {
        const videoId = decodeURIComponent(mediaMatch[1]);
        const filename = decodeURIComponent(mediaMatch[2]);
        if (!isSafeSegment(videoId) || !isSafeSegment(filename)) {
          return jsonResponse({ error: "Invalid media path" }, 400);
        }

        const key = "clips/" + videoId + "/" + filename;
        const object = await env.CLIPS_BUCKET.get(key, { range: request.headers });
        if (!object) {
          return jsonResponse({ error: "Clip not found" }, 404);
        }

        const headers = new Headers();
        object.writeHttpMetadata(headers);
        headers.set("etag", object.httpEtag);
        headers.set("Accept-Ranges", "bytes");
        if (!headers.get("Content-Type")) {
          headers.set("Content-Type", filename.endsWith(".json") ? "application/json" : "video/mp4");
        }

        if (object.range) {
          const offset = object.range.offset ?? 0;
          const length = object.range.length ?? object.size - offset;
          headers.set("Content-Range", "bytes " + offset + "-" + (offset + length - 1) + "/" + object.size);
          headers.set("Content-Length", String(length));
          return new Response(object.body, { status: 206, headers });
        }

        headers.set("Content-Length", String(object.size));
        return new Response(object.body, { status: 200, headers });
      }

      const uploadMatch = path.match(/^\/api\/upload\/([^/]+)\/([^/]+)$/);
      if (request.method === "PUT" && uploadMatch) {
        if (!(await verifyBearerToken(request, env.SYNC_API_KEY))) {
          return jsonResponse({ error: "Unauthorized" }, 401);
        }
        const videoId = decodeURIComponent(uploadMatch[1]);
        const filename = decodeURIComponent(uploadMatch[2]);
        if (!isSafeSegment(videoId) || !isSafeSegment(filename)) {
          return jsonResponse({ error: "Invalid upload path" }, 400);
        }
        if (!request.body) {
          return jsonResponse({ error: "Empty body" }, 400);
        }
        const contentLength = request.headers.get("Content-Length");
        if (!contentLength) {
          return jsonResponse({ error: "Content-Length header is required" }, 411);
        }

        const key = "clips/" + videoId + "/" + filename;
        const contentType = filename.endsWith(".json")
          ? "application/json; charset=utf-8"
          : "video/mp4";
        const putObj = await env.CLIPS_BUCKET.put(key, request.body, {
          httpMetadata: { contentType },
        });
        logEvent("info", "r2_upload", { key, size: putObj.size });
        return jsonResponse({ ok: true, key, size: putObj.size, etag: putObj.etag });
      }

      if (request.method === "GET" && path === "/api/postiz/channels") {
        if (!(await verifyBearerToken(request, env.SYNC_API_KEY))) {
          return jsonResponse({ error: "Unauthorized" }, 401);
        }
        const postizToken = await resolvePostizToken(env);
        if (!postizToken) {
          return jsonResponse({ error: "Postiz is not connected yet. Click Connect Postiz first." }, 400);
        }
        const resp = await fetch(postizBase + "/integrations", {
          headers: { Authorization: postizToken },
        });
        const data = await resp.json();
        return jsonResponse(data, resp.status);
      }

      const publishMatch = path.match(/^\/api\/videos\/([^/]+)\/publish$/);
      if (request.method === "POST" && publishMatch) {
        if (!(await verifyBearerToken(request, env.SYNC_API_KEY))) {
          return jsonResponse({ error: "Unauthorized" }, 401);
        }
        const postizToken = await resolvePostizToken(env);
        if (!postizToken) {
          return jsonResponse({ error: "Postiz is not connected yet. Click Connect Postiz first." }, 400);
        }

        const videoId = decodeURIComponent(publishMatch[1]);
        if (!isSafeSegment(videoId)) {
          return jsonResponse({ error: "Invalid videoId" }, 400);
        }
        const manifestKey = "clips/" + videoId + "/manifest.json";
        const manifestObj = await env.CLIPS_BUCKET.get(manifestKey);
        if (!manifestObj) {
          return jsonResponse({ error: "Video manifest not found in R2" }, 404);
        }
        const manifest = await manifestObj.json();
        const body = await request.json().catch(() => ({}));
        const postType = ["draft", "schedule", "now"].includes(body.postiz_type)
          ? body.postiz_type
          : "draft";

        const intResp = await fetch(postizBase + "/integrations", {
          headers: { Authorization: postizToken },
        });
        if (!intResp.ok) {
          return jsonResponse({ error: "Failed to fetch Postiz integrations (" + intResp.status + ")" }, 502);
        }
        const integrations = await intResp.json();
        const integrationIds = (integrations || []).filter((i) => !i.disabled).map((i) => i.id);
        if (!integrationIds.length) {
          return jsonResponse({ error: "No active Postiz integrations found" }, 400);
        }

        const gapHours = Number(env.POSTIZ_SCHEDULE_GAP_HOURS || "6");
        const baseMs = Date.now() + 3600 * 1000;
        const created = [];

        for (let i = 0; i < (manifest.clips || []).length; i += 1) {
          const clip = manifest.clips[i];
          const filename = String(clip.clip_path || "").split(/[/\\]/).pop() || ("clip_" + String(clip.index).padStart(2, "0") + ".mp4");
          const clipObj = await env.CLIPS_BUCKET.get("clips/" + videoId + "/" + filename);
          if (!clipObj) continue;

          const media = await streamUploadToPostiz(postizBase, postizToken, filename, clipObj);
          const scheduledIso = new Date(baseMs + i * gapHours * 3600 * 1000).toISOString();
          const caption = buildCaption(manifest.source?.title || videoId, clip);

          const postResp = await fetch(postizBase + "/posts", {
            method: "POST",
            headers: {
              Authorization: postizToken,
              "Content-Type": "application/json",
            },
            body: JSON.stringify({
              type: postType,
              shortLink: false,
              date: scheduledIso,
              tags: [],
              posts: integrationIds.map((id) => ({
                integration: { id },
                value: [{ content: caption, image: [{ id: media.id, path: media.path }] }],
                settings: {},
              })),
            }),
          });
          if (!postResp.ok) {
            const errText = await postResp.text();
            throw new Error("Postiz create post failed (" + postResp.status + "): " + errText.slice(0, 300));
          }
          created.push({
            clip_index: clip.index,
            media,
            post_type: postType,
            scheduled_at: scheduledIso,
            response: await postResp.json(),
          });
        }

        manifest.postiz_posts = created;
        await env.CLIPS_BUCKET.put(manifestKey, JSON.stringify(manifest, null, 2), {
          httpMetadata: { contentType: "application/json; charset=utf-8" },
        });
        logEvent("info", "postiz_published", { videoId, count: created.length, postType });
        return jsonResponse({ published: created.length, postiz_posts: created });
      }

      return jsonResponse({ error: "Not found" }, 404);
    } catch (err) {
      logEvent("error", "worker_error", { message: err?.message || String(err) });
      return jsonResponse({ error: err?.message || "Internal Server Error" }, 500);
    }
  },
};
