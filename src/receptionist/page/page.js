// Draws whatever the server last sent. The page decides nothing.
// Names come from callers, so text is only ever set as text, never as HTML.
const $ = (id) => document.getElementById(id);

const STATUS = {
  ready: "Ready for a call",
  connecting: "Connecting",
  listening: "Listening",
  thinking: "Thinking",
  speaking: "Speaking",
  "hanging up": "Hanging up",
  ended: "Call ended",
};
const NOTE = {
  waiting: "Pencilled in. It isn't booked until the caller says yes.",
  booked: "Booked, and in the calendar.",
  unknown: "The calendar didn't answer, so this may or may not be booked. The time is held.",
};

let shown = null;

function element(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text;
  return made;
}

function clock(minutes) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}`;
}

function setText(id, text) {
  // Writing the same words again would make a screen reader repeat them.
  if ($(id).textContent !== text) $(id).textContent = text;
}

function drawLines(lines) {
  const list = $("lines");
  if (lines.length < list.children.length) list.replaceChildren();
  const fresh = lines.slice(list.children.length);
  for (const { who, words } of fresh) list.append(element("li", who, words));
  if (fresh.length) list.scrollTop = list.scrollHeight;
}

function drawDiary(diary, booking) {
  if (!diary) return;
  setText("day", diary.day);
  const here = booking && booking.date === diary.date ? booking : null;
  setText("note", diary.problem || (here ? NOTE[here.state] : ""));

  const book = $("book");
  book.replaceChildren();
  if (diary.from === undefined) return; // closed that day
  const length = diary.to - diary.from;
  const percent = (minutes) => `${(100 * (minutes - diary.from)) / length}%`;

  for (let at = Math.ceil(diary.from / 60) * 60; at <= diary.to; at += 60) {
    const hour = element("div", "hour");
    hour.append(element("span", "", clock(at)));
    hour.style.top = percent(at);
    book.append(hour);
  }
  // Once booked, the calendar has the entry too. Draw it once.
  const entries = diary.entries.filter((entry) => !here || entry.id !== here.id);
  if (here) entries.push(here);
  entries.sort((a, b) => a.from - b.from);
  for (const entry of entries) {
    const from = Math.max(entry.from, diary.from);
    const to = Math.min(entry.to, diary.to);
    const box = element("div", `entry ${entry.state || ""}`);
    box.append(element("time", "", clock(entry.from)), entry.title);
    box.style.top = percent(from);
    box.style.height = `calc(${(100 * (to - from)) / length}% - 2px)`;
    book.append(box);
  }
}

function draw(board) {
  document.title = board.name;
  setText("name", board.name);
  setText("status", STATUS[board.status]);
  setText("problem", board.problem || "");
  $("problem").hidden = !board.problem;
  drawLines(board.lines);

  const diaryNow = JSON.stringify([board.diary, board.booking]);
  const diaryBefore = shown && JSON.stringify([shown.diary, shown.booking]);
  if (diaryNow !== diaryBefore) drawDiary(board.diary, board.booking);

  const idle = board.status === "ready" || board.status === "ended";
  const button = $("button");
  button.textContent = idle ? "Start call" : "Hang up";
  button.classList.toggle("hang-up", !idle);
  button.disabled = board.status === "hanging up";
  shown = board;
}

$("button").addEventListener("click", async () => {
  const idle = shown.status === "ready" || shown.status === "ended";
  $("button").disabled = true; // until the server answers with a new board
  try {
    await fetch(idle ? "/start" : "/hang-up", { method: "POST" });
  } catch {
    lost();
  }
});

function lost() {
  setText("status", "Not connected");
  setText("problem", "The receptionist has stopped. Run it again in Terminal.");
  $("problem").hidden = false;
  $("button").disabled = true;
}

const events = new EventSource("/events");
events.onmessage = (event) => draw(JSON.parse(event.data));
events.onerror = lost; // the browser keeps trying, and draw() clears this
