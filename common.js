// Shared by index.html and subscriptions.html

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else node.setAttribute(k, v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}

function ago(unix) {
  const s = Date.now() / 1000 - unix;
  if (s < 60) return "just now";
  for (const [unit, secs] of [["year", 31536000], ["month", 2592000], ["week", 604800], ["day", 86400], ["hour", 3600], ["minute", 60]]) {
    // Years of 365 days, as YouTube's "3 years ago" is read, until a century, when they'd drift: from
    // there, years as long as the calendar's on average, so a book from 399 BC is 2424 years old in 2026.
    const n = Math.floor(s / (unit === "year" && s >= 100 * secs ? 31556952 : secs));
    if (n >= 1) return `${n} ${unit}${n > 1 ? "s" : ""} ago`;
  }
}

// Such as "09:30", for a unix time.
function clock(unix) {
  const d = new Date(unix * 1000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

// A time with its day, when that isn't today: "14:30", "midnight" (the end of today), "tomorrow
// 09:00", "Mon 09:00" within the week, else "Mon, Nov 30 09:00".
function when(unix) {
  const d = new Date(unix * 1000), today = new Date();
  const days = Math.round((new Date(d).setHours(0, 0, 0, 0) - new Date(today).setHours(0, 0, 0, 0)) / 86400000);
  if (days === 0) return clock(unix);
  if (days === 1 && d.getHours() === 0 && d.getMinutes() === 0) return "midnight";
  if (days === 1) return `tomorrow ${clock(unix)}`;
  const opts = days > 1 && days < 7 ? { weekday: "short" } : { weekday: "short", day: "numeric", month: "short" };
  return `${d.toLocaleDateString(undefined, opts)} ${clock(unix)}`;
}

// GET path, or with a body, POST it as JSON. Returns { ok, data }; a server that doesn't answer is an error too.
async function api(path, body) {
  const res = await fetch(path, body ? {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  } : undefined).catch(() => null);
  if (!res) return { ok: false, data: { error: "the server didn't answer" } };
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, data };
}

const messageEl = document.getElementById("message");

// Show a message, with a button after it when action ({label, run}) is given, as for undoing what
// it reports. The next message replaces both.
function say(text, isError = false, action = null) {
  messageEl.textContent = text;
  messageEl.className = isError ? "error" : "";
  if (action) {
    const button = el("button", { type: "button", class: "message-action" }, action.label);
    button.addEventListener("click", () => {
      button.disabled = true;
      action.run();
    });
    messageEl.append(" ", button);
  }
}

const AGE_UNITS = { days: 86400, weeks: 7 * 86400, months: 30 * 86400, years: 365 * 86400 };

// What "Tag posts" can compare (see server.TAG_RULE_FIELDS): each detail's kind, its comparisons, and
// for numbers the unit they're given in.
const NUMBER_OPS = { over: "is more than", under: "is less than" };
const TEXT_OPS = { contains: "contains", lacks: "doesn't contain" };
const TAG_RULE_FIELDS = {
  age: { label: "age", kind: "number", ops: NUMBER_OPS, unit: "age" },
  length: { label: "length", kind: "number", ops: NUMBER_OPS, unit: "minutes" },
  title: { label: "title", kind: "text", ops: TEXT_OPS },
  description: { label: "description", kind: "text", ops: TEXT_OPS },
  author: { label: "author", kind: "text", ops: TEXT_OPS },
  address: { label: "address", kind: "text", ops: TEXT_OPS },
  type: { label: "type", kind: "type", ops: { is: "is", isnt: "isn't" } },
};
const POST_TYPES = { video: "video", audio: "audio", image: "image", article: "article" };  // as server.POST_TYPES
const TAG_NAMES = { green: "show again soon", white: "maybe later", red: "don't show again" };

// A length in minutes as "5 min" or "2 h 5 min", or null when it isn't known.
function lengthLabel(estimated) {
  const minutes = estimated > 0 ? Math.max(1, Math.round(estimated)) : null;
  return minutes == null ? null
    : minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h${minutes % 60 ? ` ${minutes % 60} min` : ""}`;
}

const postCount = (n) => `${n} post${n === 1 ? "" : "s"}`;  // "1 post", "2 posts"

const NEW_FOLDER = "\u0000new";

// What a subscription's posts are, as a dropdown: the summary names the type most of them have, and
// opened it lists each type with the rules that gave it (see server.media_type_counts), each rule with
// how many posts it applied to and one of them, and last the posts whose type isn't known yet and why.
// Null for a subscription without posts.
function mediaTypeDetails(s) {
  const types = s.media_types || [];
  const total = types.reduce((n, t) => n + t.count, 0);
  if (!total) return null;
  const top = types.find((t) => t.type);  // types the server knows come first, so it's the most common
  const unknown = types.find((t) => !t.type)?.count || 0;
  const name = (type) => type ? type[0].toUpperCase() + type.slice(1) : "Not known yet";
  const later = unknown ? `; ${unknown} not known yet` : "";
  const summary = !top ? `Media type: not known yet for ${total > 1 ? `all ${total} posts` : "its post"}`
    : top.count === total ? `Media type: ${top.type}${total > 1 ? `, all ${total} posts` : ""}`
    : top.count === total - unknown ? `Media type: ${top.type}${later}`
    : `Media type: mostly ${top.type}, ${top.count} of ${total} posts${later}`;
  const details = el("details", { class: "media-types" },
    el("summary", {}, summary),
    el("ul", {}, ...types.map((t) => el("li", {},
      el("strong", {}, `${name(t.type)}: ${postCount(t.count)}`),
      el("ul", {}, ...t.reasons.map((r) => el("li", {},
        `${r.reason[0].toUpperCase()}${r.reason.slice(1)} (${postCount(r.count)}), such as `,
        el("em", {}, `“${r.example}”`))))))),
    el("p", {}, "A post's type comes from the first rule that applies to it, and gives it that type's points ",
      "(Video, Audio, Image or Article in Settings). One whose type isn't known yet gets none, and waits ",
      "with the posts missing details."));
  details.open = openMediaTypes.has(s.url);  // stays open when the page shows the subscription again
  details.addEventListener("toggle", () => details.open ? openMediaTypes.add(s.url) : openMediaTypes.delete(s.url));
  return details;
}
const openMediaTypes = new Set();

// The banner while the daily limit holds back posts (see server.limit_paused): which subscriptions'
// changes went past it, and a button to allow them, after which onAllowed reloads. Removed when not paused.
function showPaused(paused, onAllowed) {
  document.getElementById("paused-banner")?.remove();
  if (!paused) return;
  const n = (k) => k.toLocaleString();
  const changes = paused.subscriptions.map((s) => {
    const parts = [s.added ? `add ${n(s.added)} post${s.added === 1 ? "" : "s"}` : "",
                   s.removed ? `remove ${n(s.removed)} post${s.removed === 1 ? "" : "s"}` : ""].filter(Boolean);
    return el("li", {}, el("a", { href: `/subscription?url=${encodeURIComponent(s.url)}` }, s.title), ` would ${parts.join(" and ")}`);
  });
  const allow = el("button", { type: "button" }, "Allow and continue");
  allow.addEventListener("click", async () => {
    allow.disabled = true;
    const { ok } = await api("/api/daily-limit/allow", {});
    if (!ok) say("It isn't paused any more.");
    onAllowed();
  });
  const banner = el("section", { id: "paused-banner", class: "paused-banner", role: "alert" },
    el("strong", {}, `Subscriptions paused since ${when(paused.since)}: `),
    `a change went past the limit of ${n(paused.limit)} posts added or removed a day, so it wasn't saved, and no subscription is checked until you allow it.`,
    el("ul", {}, ...changes),
    el("p", {}, "If that's expected, such as a big channel you just subscribed to, allow it. If not, unsubscribe from it first; allowing then just resumes the others."),
    allow);
  document.querySelector("main").before(banner);
}

// Whether a subscription's full refresh (see fullRefreshStatus) is under way, so its page looks again soon.
const refreshing = (s) => !!s.full_refresh && s.full_refresh.phase !== "done";

// A subscription's full refresh, from server.full_refresh_status: its progress while under way, then what
// it changed, with each post whose length or media type changed. Null if there hasn't been one.
function fullRefreshStatus(s) {
  const run = s.full_refresh;
  if (!run) return null;
  if (run.phase === "queued" || run.phase === "feed") return el("div", { class: "full-refresh", role: "status" }, "Refreshing everything: reading the source again…");
  if (run.phase === "details") {
    return el("div", { class: "full-refresh", role: "status" },
      `Refreshing everything: fetched the details of ${run.done} of ${postCount(run.total)} `,
      el("progress", { max: String(run.total || 1), value: String(run.done) }));
  }
  if (run.error) return el("div", { class: "full-refresh error", role: "status" }, `The refresh ${when(run.finished)} stopped: ${run.error}`);
  const sum = run.summary;
  const described = (d) => [lengthLabel(d.minutes) || "no length", d.media || "type not known"].join(" ");
  const parts = [
    sum.new ? `${postCount(sum.new)} new` : "",
    `${sum.changed.length ? postCount(sum.changed.length) : "no posts"} with a new length or type`,
    sum.gone ? `${postCount(sum.gone)} gone from the web, so removed` : "",
    sum.missing ? `${sum.missing} still missing details` : "",
    sum.failed ? `${sum.failed} couldn't be fetched` : "",
  ].filter(Boolean);
  const text = run.cancelled
    ? `Refresh cancelled ${when(run.finished)}, after ${run.done} of ${postCount(run.total)}: ${parts.join(", ")}.`
    : `Refreshed everything ${when(run.finished)}: ${parts.join(", ")}.`;
  if (!sum.changed.length) return el("div", { class: "full-refresh", role: "status" }, text);
  return el("details", { class: "full-refresh", role: "status" }, el("summary", {}, text),
    el("ul", {}, ...sum.changed.map((c) => el("li", {},
      el("a", { href: c.url, target: "_blank", rel: "noopener noreferrer" }, c.title),
      `: ${described(c.before)} → ${described(c.after)}`))));
}

// A subscription's controls, shared by the Subscriptions page and a subscription's own page: move it to
// another folder (of folders, the names of all of them), check it for new posts, refresh everything,
// tag the posts that meet a rule and unsubscribe. onUpdate gets the new list of subscriptions and the folders after
// each change, and whether the daily limit is paused (see showPaused); onRemoved is called instead after
// unsubscribing, if given.
function subscriptionControls(s, onUpdate, onRemoved, folders = []) {
  // Folder: moved as soon as you choose one. "New folder…" asks for its name.
  const folderSelect = el("select", { "aria-label": `Folder for ${s.title}` },
    el("option", { value: "" }, "No folder"),
    ...folders.map((f) => el("option", { value: f }, f)),
    el("option", { value: NEW_FOLDER }, "New folder…"));
  folderSelect.value = s.folder || "";
  folderSelect.addEventListener("change", async () => {
    let folder = folderSelect.value;
    if (folder === NEW_FOLDER) {
      folder = (prompt(`Name of the new folder for ${s.title}:`) || "").trim();
      if (!folder) {
        folderSelect.value = s.folder || "";
        return;
      }
    }
    folderSelect.disabled = true;
    const { ok, data } = await api("/api/subscriptions/folder", { url: s.url, folder });
    folderSelect.disabled = false;
    say(ok ? (folder ? `Moved ${s.title} to ${folder}.` : `Moved ${s.title} out of ${s.folder}.`)
      : `Couldn't move ${s.title}: ${data.error || "unknown error"}`, !ok);
    if (!ok) folderSelect.value = s.folder || "";
    if (data.subscriptions) onUpdate(data.subscriptions, data.folders, data.paused);
  });
  const folderForm = el("div", { class: "folder-edit" }, el("label", {}, "Folder", folderSelect));

  const checkBtn = el("button", { type: "button", title: "Read its feed for new posts now. Details already fetched are kept." },
    s.checking ? "Checking…" : "Check for new posts");
  if (s.checking) checkBtn.disabled = true;
  checkBtn.addEventListener("click", async () => {
    checkBtn.disabled = true;
    checkBtn.textContent = "Checking…";
    const { ok, data } = await api("/api/subscriptions/check", { url: s.url });
    if (!ok) say("That subscription is no longer in feeds.txt.", true);
    if (data.subscriptions) onUpdate(data.subscriptions, data.folders, data.paused);
  });

  // Rebuild the subscription from scratch (see server.full_refresh_subscription), or, while it runs,
  // cancel it: fetches already done stay done. Its progress and result show in fullRefreshStatus.
  const fullBtn = refreshing(s)
    ? el("button", { type: "button", title: "Stop refreshing: no more fetches are queued and those still waiting are dropped. What's been fetched so far stays." }, "Cancel refresh")
    : el("button", { type: "button", title: "Read everything again from scratch: the source, then every post's own page. Only each post's address and what you did with it are kept. Posts whose page is gone are removed; posts whose details can't be fetched wait outside the main feed." },
      "Refresh everything");
  fullBtn.addEventListener("click", async () => {
    const cancelling = refreshing(s);
    fullBtn.disabled = true;
    fullBtn.textContent = cancelling ? "Cancelling…" : "Refreshing…";
    const { ok, data } = await api(cancelling ? "/api/subscriptions/full-refresh/cancel" : "/api/subscriptions/full-refresh", { url: s.url });
    if (!ok) say(cancelling ? "That refresh had already finished." : "That subscription is no longer in feeds.txt.", true);
    if (data.subscriptions) onUpdate(data.subscriptions, data.folders, data.paused);
  });

  // Tag the posts that meet a rule on one of their details (see server.tag_rule) with a tag of your
  // choice. Posts you've already tagged keep their tag. The message after it can undo it.
  const fieldSelect = el("select", { "aria-label": `Detail for ${s.title}` },
    ...Object.entries(TAG_RULE_FIELDS).map(([f, { label }]) => el("option", { value: f }, label)));
  const opSelect = el("select", { "aria-label": "Comparison" });
  const numberInput = el("input", { type: "number", min: "0", step: "any", value: "1", "aria-label": "Number" });
  const textInput = el("input", { type: "text", "aria-label": "Text" });
  const unitSelect = el("select", { "aria-label": "Unit" }, ...Object.keys(AGE_UNITS).map((u) => el("option", { value: u }, u)));
  unitSelect.value = "years";
  const typeSelect = el("select", { "aria-label": "Type" }, ...Object.entries(POST_TYPES).map(([t, label]) => el("option", { value: t }, label)));
  const minutesLabel = el("span", {}, "minutes");
  const tagSelect = el("select", { "aria-label": "Tag" }, ...Object.entries(TAG_NAMES).map(([c, label]) => el("option", { value: c }, label)));
  tagSelect.value = "red";
  const valueSlot = el("span", { class: "tag-value" });
  function showField() {
    const { kind, ops, unit } = TAG_RULE_FIELDS[fieldSelect.value];
    opSelect.replaceChildren(...Object.entries(ops).map(([op, label]) => el("option", { value: op }, label)));
    numberInput.required = kind === "number";
    textInput.required = kind === "text";
    const input = kind === "number" ? numberInput : kind === "text" ? textInput : typeSelect;
    valueSlot.replaceChildren(input, unit === "age" ? unitSelect : unit === "minutes" ? minutesLabel : "");
  }
  fieldSelect.addEventListener("change", showField);
  showField();
  const tagForm = el("form", { class: "tag-edit" }, "Tag posts whose", fieldSelect, opSelect, valueSlot,
    "as", tagSelect, el("button", { type: "submit" }, "Tag"));
  tagForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const field = fieldSelect.value, { kind, unit } = TAG_RULE_FIELDS[field];
    let value, shown;
    if (kind === "number") {
      value = Number(numberInput.value) * (unit === "age" ? AGE_UNITS[unitSelect.value] : 1);
      shown = `${numberInput.value} ${unit === "age" ? unitSelect.value : "minutes"}`;
    } else if (kind === "text") {
      value = textInput.value.trim();
      shown = `“${value}”`;
    } else {
      value = typeSelect.value;
      shown = POST_TYPES[value];
    }
    const rule = `whose ${fieldSelect.selectedOptions[0].textContent} ${opSelect.selectedOptions[0].textContent} ${shown}`;
    const tag = TAG_NAMES[tagSelect.value];
    if (!confirm(`Tag the posts in ${s.title} ${rule} as “${tag}”? Posts you've already tagged keep their tag.`)) return;
    const color = tagSelect.value;
    const { ok, data } = await api("/api/subscriptions/tag", { url: s.url, field, op: opSelect.value, value, tag: color });
    if (!ok) say(`Couldn't tag posts: ${data.error || "is it still in feeds.txt?"}`, true);
    else say(`Tagged ${postCount(data.marked)} in ${s.title} ${rule} as “${tag}”.`, false,
      data.marked ? { label: "Undo", run: () => untag(data.tagged, color, tag) } : null);
    if (data.subscriptions) onUpdate(data.subscriptions, data.folders, data.paused);
  });
  // Undo a tagging: posts you've tagged differently since keep their new tag.
  async function untag(tagged, color, tag) {
    const { ok, data } = await api("/api/subscriptions/untag", { url: s.url, posts: tagged, tag: color });
    say(ok ? `Removed “${tag}” from ${postCount(data.untagged)} in ${s.title}.`
      : `Couldn't undo: ${data.error || "is it still in feeds.txt?"}`, !ok);
    if (data.subscriptions) onUpdate(data.subscriptions, data.folders, data.paused);
  }

  const removeBtn = el("button", { type: "button", class: "danger" }, "Unsubscribe");
  removeBtn.addEventListener("click", async () => {
    if (!confirm(`Unsubscribe from ${s.title}? Its posts will disappear from the feed, along with which ones you opened or tagged.`)) return;
    const { ok, data } = await api("/api/subscriptions/remove", { url: s.url });
    say(ok ? `Unsubscribed from ${s.title}.` : "Couldn't unsubscribe; it may already be gone.", !ok);
    if (ok && onRemoved) return onRemoved();
    if (data.subscriptions) onUpdate(data.subscriptions, data.folders, data.paused);
  });

  return { folderForm, tagForm, actions: el("div", { class: "actions" }, checkBtn, fullBtn, removeBtn),
           refreshStatus: fullRefreshStatus(s) };
}
