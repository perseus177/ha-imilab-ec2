/*
 * The motion clips of the IMILAB EC2 cameras as a list, the newest first.
 * A click opens the photo, with a button to play the clip below it. Looks like the timeline card of LLM Vision on purpose,
 * so that both fit on one dashboard.
 *
 *   type: custom:imilab-ec2-clips-card
 *   number_of_events: 10        # how many to show at first
 *   title: Motion               # optional
 *   cameras:                    # optional; without it every camera is shown
 *     - folder: balkon
 *       name: Balcony
 *   media_dir: local            # only with a media folder of another name
 *
 * A link opens one motion straight away, for a notification for example:
 *   /lovelace/cameras?clip=balkon/2026-12-30/13-09-00
 */
const ROOT = "media-source://media_source";
const REFRESH = 30000;
// The clips are 30 s long; the clock over the picture goes on a little further.
const CLOCK_SECONDS = 120;
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const FILE = /^(\d{2})-(\d{2})-(\d{2})\.(mp4|jpg)$/;
const LINK = /^([\w-]+)\/(\d{4}-\d{2}-\d{2})\/(\d{2}-\d{2}-\d{2})$/;
// The photo is there first; its video follows, usually within seconds.
const VIDEO_WAIT = 3000;
const VIDEO_TRIES = 60;

const TEXTS = {
  en: {
    motion: "Motion",
    person: "Person",
    today: "Today",
    yesterday: "Yesterday",
    none: "No motion recorded yet",
    older: "Show older",
    close: "Close",
    play: "Play video",
    saving: "The video is being saved…",
    clock: "Date and time",
    failed: "The clip could not be played",
  },
  sk: {
    motion: "Pohyb",
    person: "Človek",
    today: "Dnes",
    yesterday: "Včera",
    none: "Zatiaľ žiadny zaznamenaný pohyb",
    older: "Zobraziť staršie",
    close: "Zavrieť",
    play: "Prehrať video",
    saving: "Video sa ešte ukladá…",
    clock: "Dátum a čas",
    failed: "Video sa nepodarilo prehrať",
  },
  cs: {
    motion: "Pohyb",
    person: "Člověk",
    today: "Dnes",
    yesterday: "Včera",
    none: "Zatím žádný zaznamenaný pohyb",
    older: "Zobrazit starší",
    close: "Zavřít",
    play: "Přehrát video",
    saving: "Video se ještě ukládá…",
    clock: "Datum a čas",
    failed: "Video se nepodařilo přehrát",
  },
};

const CARD_CSS = `
  :host { display: block; }
  ha-card { padding: 16px; box-sizing: border-box; overflow: hidden; }
  .header { font-size: 1.3em; font-weight: 600; padding: 0 0 5px 0; }
  .date { font-weight: var(--ha-font-weight-medium, 500); font-size: var(--ha-font-size-l, 16px);
    margin: 0; color: var(--primary-text-color); }
  .event { display: flex; align-items: center; height: 75px; margin: 0 0 8px 0; padding: 0;
    width: 100%; min-width: 0; overflow: hidden; cursor: pointer; background: none; border: none;
    text-align: left; font: inherit; color: inherit; }
  .event:last-child { margin-bottom: 0; }
  .event:focus-visible { outline: 2px solid var(--primary-color); }
  .icon { width: 36px; height: 36px; border-radius: 50%; display: flex; align-items: center;
    justify-content: center; margin-right: 10px; flex-shrink: 0;
    background: rgba(117, 117, 117, 0.2); color: rgb(117, 117, 117); }
  .details { flex-grow: 1; min-width: 0; }
  .details h3 { font-weight: var(--ha-font-weight-medium, 500); font-size: var(--ha-font-size-m, 14px);
    margin: 0; color: var(--primary-text-color); white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis; }
  .details p { font-weight: var(--ha-font-weight-normal, 400); font-size: var(--ha-font-size-s, 12px);
    margin: 0; color: var(--secondary-text-color); white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis; }
  .photo { position: relative; height: 100%; aspect-ratio: 1/1; margin-left: auto; flex-shrink: 0;
    border-radius: 12px; overflow: hidden; background: var(--secondary-background-color, #eee); }
  .photo img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .older { display: block; width: 100%; padding: 8px; background: none; border: none; cursor: pointer;
    color: var(--primary-color); font: inherit; font-weight: 500; }
  .empty { text-align: center; padding: 24px 0; color: var(--secondary-text-color); }
`;

const POPUP_CSS = `
  .overlay { position: fixed; inset: 0; background: rgba(0, 0, 0, 0.5); display: flex;
    align-items: center; justify-content: center; z-index: 1000; opacity: 0;
    transition: opacity 0.2s ease; }
  .overlay.show { opacity: 1; }
  .content { position: relative; padding: 20px; max-width: 500px; width: 100%;
    max-height: 94vh; overflow-y: auto; transform: scale(0.9); transition: transform 0.2s ease;
    background: var(--ha-card-background, var(--card-background-color, #f3f3f3));
    color: var(--primary-text-color); border-radius: var(--ha-card-border-radius, 25px); }
  .overlay.show .content { transform: scale(1); }
  .close { background: none; border: none; cursor: pointer; padding: 0; color: inherit;
    display: flex; align-items: center; height: 33px; }
  h2 { margin: 0; text-align: center; font-family: var(--ha-font-family-heading, "Roboto"); }
  p { margin: 10px 0 0; text-align: center; font-weight: var(--ha-font-weight-medium, 500);
    font-family: var(--ha-font-family-body, "Roboto"); }
  img, video { width: 100%; aspect-ratio: 16/9; display: block; margin-top: 16px; }
  p + img { margin-top: 38px; }
  .play { display: flex; align-items: center; justify-content: center; gap: 8px; width: 100%;
    margin-top: 16px; padding: 10px 16px; border: none; border-radius: 12px; cursor: pointer; font: inherit;
    font-weight: 500; background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .play:disabled { opacity: 0.6; cursor: default; }
  video { background: #000; }
  video::cue { font-size: 110%; background: rgba(0, 0, 0, 0.45); }
  img, video {
    border-radius: calc(var(--ha-card-border-radius, 25px) - 10px); }
  .failed { color: var(--error-color, #d32f2f); }
  @media (max-width: 768px) {
    .content { box-sizing: border-box; max-width: 100%; max-height: 100%; height: 100%; padding: 15px;
      border-radius: 0; }
    .close { margin-top: 10px; }
  }
`;

function make(tag, props = {}, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key in element) element[key] = value;
    else element.setAttribute(key, value);
  }
  element.append(...children);
  return element;
}

/*
 * The camera records a plain picture without a clock. This is one, as subtitles:
 * unlike an element over the video it is there in full screen as well.
 */
function clock(event) {
  const two = (number) => String(number).padStart(2, "0");
  const start = Date.parse(`${event.day}T${event.time}Z`); // reckoned in UTC, so nothing shifts
  const lines = ["WEBVTT"];
  for (let second = 0; second < CLOCK_SECONDS; second += 1) {
    const [day, time] = new Date(start + second * 1000).toISOString().split(/[T.]/);
    const at = (value) => `00:${two(Math.floor(value / 60))}:${two(value % 60)}.000`;
    lines.push(`${at(second)} --> ${at(second + 1)} line:0 position:1% align:start\n${day} ${time}`);
  }
  return new Blob([lines.join("\n\n")], { type: "text/vtt" });
}

class ImilabEc2ClipsCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._days = new Map(); // finished days do not change, so list them once
    this._urls = new Map();
    this._events = null;
    this._shown = "";
  }

  setConfig(config) {
    if (config.cameras && !Array.isArray(config.cameras)) {
      throw new Error("cameras has to be a list");
    }
    this._config = config;
    this._count = Number(config.number_of_events) || 10;
    this._step = this._count;
    this._shown = "";
    if (this._hass) this._load();
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) this._load();
  }

  connectedCallback() {
    this._timer = setInterval(() => this._load(), REFRESH);
    this._visible = () => document.visibilityState === "visible" && this._load();
    document.addEventListener("visibilitychange", this._visible);
    this._moved = () => this._follow();
    window.addEventListener("location-changed", this._moved);
    if (this._hass) this._load();
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    document.removeEventListener("visibilitychange", this._visible);
    window.removeEventListener("location-changed", this._moved);
  }

  getCardSize() {
    return 3 + 2 * this._step;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  static getStubConfig() {
    return { number_of_events: 10 };
  }

  get _language() {
    return this._hass?.locale?.language || this._hass?.language || "en";
  }

  _text(key) {
    return (TEXTS[this._language.split("-")[0]] || TEXTS.en)[key];
  }

  // -- data ----------------------------------------------------------------

  async _browse(id) {
    const folder = await this._hass.callWS({
      type: "media_source/browse_media",
      media_content_id: id,
    });
    return folder.children || [];
  }

  /* The clips the cloud has recognised a person in. The list works without. */
  async _whoIsThere() {
    try {
      const folders = await this._hass.callWS({ type: "imilab_ec2/people" });
      this._people = new Set(
        Object.entries(folders).flatMap(([folder, clips]) => clips.map((clip) => `${folder}/${clip}`))
      );
    } catch (err) {
      this._people = this._people || new Set();
    }
  }

  _isPerson(event) {
    const folder = event.folder.split("/").pop();
    return !!this._people?.has(`${folder}/${event.day}/${event.time.replace(/:/g, "-")}`);
  }

  get _root() {
    return `${ROOT}/${this._config.media_dir || "local"}/imilab_ec2`;
  }

  async _cameras() {
    if (this._config.cameras) {
      return this._config.cameras.map((camera) => {
        const folder = typeof camera === "string" ? camera : camera.folder;
        return { id: `${this._root}/${folder}`, name: camera.name || folder };
      });
    }
    const folders = await this._browse(this._root);
    return folders.map((folder) => {
      const name = folder.title.replace(/_/g, " ");
      return { id: folder.media_content_id, name: name[0].toUpperCase() + name.slice(1) };
    });
  }

  async _day(camera, folder, newest) {
    const known = this._days.get(folder.media_content_id);
    if (known && !newest) return known;
    const files = new Map();
    for (const file of await this._browse(folder.media_content_id)) {
      const match = FILE.exec(file.title);
      if (!match) continue;
      const time = match.slice(1, 4).join(":");
      if (!files.has(time)) files.set(time, {});
      files.get(time)[match[4]] = file.media_content_id;
    }
    const events = [];
    for (const [time, { mp4, jpg }] of files) {
      // The photo is saved before its video, so without one there is more to come.
      if (!mp4) continue;
      events.push({
        day: folder.title,
        time,
        camera: camera.name,
        folder: camera.id,
        video: mp4,
        photo: jpg,
      });
    }
    this._days.set(folder.media_content_id, events);
    return events;
  }

  async _load() {
    if (!this._hass || !this._config || document.visibilityState === "hidden") return;
    this._follow();
    if (this._loading) return;
    this._loading = true;
    try {
      await this._whoIsThere();
      const lists = await Promise.all(
        (await this._cameras()).map(async (camera) => {
          let days;
          try {
            days = (await this._browse(camera.id)).filter((day) => DAY.test(day.title));
          } catch (err) {
            return []; // nothing was saved for this camera yet
          }
          days.sort((a, b) => b.title.localeCompare(a.title));
          const events = [];
          for (const [index, day] of days.entries()) {
            // The last day can still grow after midnight, hence two of them.
            events.push(...(await this._day(camera, day, index < 2)));
            // One more than needed, to know whether there are older ones.
            if (events.length > this._count) break;
          }
          return events;
        })
      );
      this._events = lists
        .flat()
        .sort((a, b) => `${b.day} ${b.time}`.localeCompare(`${a.day} ${a.time}`));
    } catch (err) {
      this._events = this._events || [];
    } finally {
      this._loading = false;
    }
    this._render();
  }

  async _url(id) {
    const known = this._urls.get(id);
    // The addresses are signed for a day.
    if (known && Date.now() - known.at < 12 * 3600 * 1000) return known.url;
    const { url } = await this._hass.callWS({
      type: "media_source/resolve_media",
      media_content_id: id,
    });
    this._urls.set(id, { url, at: Date.now() });
    return url;
  }

  // -- the list ------------------------------------------------------------

  _dateLabel(day) {
    const zone = this._hass.config?.time_zone;
    const date = (moment) => moment.toLocaleDateString("sv-SE", { timeZone: zone });
    if (day === date(new Date())) return this._text("today");
    if (day === date(new Date(Date.now() - 86400000))) return this._text("yesterday");
    return this._longDate(day);
  }

  _longDate(day) {
    return new Date(`${day}T12:00:00`).toLocaleDateString(this._language, {
      day: "numeric",
      month: "long",
      year: day.slice(0, 4) === String(new Date().getFullYear()) ? undefined : "numeric",
    });
  }

  _time(event) {
    if (this._hass.locale?.time_format !== "12") return event.time.slice(0, 5);
    return new Date(`${event.day}T${event.time}`).toLocaleTimeString("en-US", {
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  _render() {
    const events = this._events.slice(0, this._count);
    const more = this._events.length > this._count;
    const today = events.length ? this._dateLabel(events[0].day) : "";
    const state = JSON.stringify([
      events.map((event) => [event.video, this._isPerson(event)]),
      more,
      today,
      this._language,
    ]);
    if (state === this._shown) return;
    this._shown = state;

    const card = make("ha-card");
    if (this._config.title) card.append(make("div", { className: "header" }, this._config.title));
    if (!events.length) card.append(make("div", { className: "empty" }, this._text("none")));
    let day = "";
    for (const event of events) {
      if (event.day !== day) {
        day = event.day;
        card.append(make("h2", { className: "date" }, this._dateLabel(day)));
      }
      const image = make("img", { alt: "", loading: "lazy" });
      image.style.visibility = "hidden";
      image.onload = () => (image.style.visibility = "");
      if (event.photo) {
        this._url(event.photo)
          .then((url) => (image.src = url))
          .catch(() => {});
      }
      const row = make(
        "button",
        { className: "event", type: "button" },
        make("div", { className: "icon" }, make("ha-icon", { icon: this._isPerson(event) ? "mdi:account" : "mdi:motion-sensor" })),
        make(
          "div",
          { className: "details" },
          make("h3", {}, this._text(this._isPerson(event) ? "person" : "motion")),
          make("p", {}, `${this._time(event)} • ${event.camera}`)
        ),
        make("div", { className: "photo" }, image)
      );
      row.addEventListener("click", () => this._open(event));
      card.append(row);
    }
    if (more) {
      const older = make("button", { className: "older", type: "button" }, this._text("older"));
      older.addEventListener("click", () => {
        this._count += this._step;
        this._load();
      });
      card.append(older);
    }
    this.shadowRoot.replaceChildren(make("style", {}, CARD_CSS), card);
  }

  // -- the clip ------------------------------------------------------------

  /* Open the motion the address asks for, if it is one of this card. */
  async _follow() {
    if (!this.isConnected || !this._hass || !this._config) return;
    const asked = () => new URLSearchParams(location.search).get("clip");
    const link = asked();
    const match = LINK.exec(link || "");
    if (!match) return;
    let camera;
    try {
      camera = (await this._cameras()).find(({ id }) => id.endsWith(`/${match[1]}`));
    } catch (err) {
      return;
    }
    // Several calls can get here at once; the first one takes it.
    if (!camera || asked() !== link) return;
    const rest = new URLSearchParams(location.search);
    rest.delete("clip");
    const search = rest.toString();
    history.replaceState(
      history.state,
      "",
      `${location.pathname}${search ? `?${search}` : ""}${location.hash}`
    );
    const folder = `${camera.id}/${match[2]}`;
    this._open({
      day: match[2],
      time: match[3].replace(/-/g, ":"),
      camera: camera.name,
      photo: `${folder}/${match[3]}.jpg`,
      folder,
      file: `${match[3]}.mp4`,
    });
  }

  /* The video of a motion that was opened by a link, once it is saved. */
  async _saved(event, wanted) {
    for (let attempt = 0; attempt < VIDEO_TRIES && wanted(); attempt += 1) {
      if (attempt) await new Promise((resolve) => setTimeout(resolve, VIDEO_WAIT));
      try {
        const file = (await this._browse(event.folder)).find(({ title }) => title === event.file);
        if (file) return file.media_content_id;
      } catch (err) {
        // the folder of a new day may not be there yet
      }
    }
    throw new Error("the video was not saved");
  }

  async _open(event) {
    const host = make("div");
    const root = host.attachShadow({ mode: "open" });
    const close = make(
      "button",
      { className: "close", type: "button", title: this._text("close") },
      make("ha-icon", { icon: "mdi:close" })
    );
    const video = make("video", { controls: true, playsInline: true, preload: "auto" });
    const subtitles = URL.createObjectURL(clock(event));
    video.append(
      make("track", { kind: "subtitles", label: this._text("clock"), src: subtitles, default: true })
    );
    const play = make(
      "button",
      { className: "play", type: "button" },
      make("ha-icon", { icon: "mdi:play" }),
      this._text("play")
    );
    const content = make(
      "div",
      { className: "content" },
      close,
      make("h2", {}, this._text("motion")),
      make("p", {}, `${this._longDate(event.day)}, ${this._time(event)} • ${event.camera}`),
      play
    );
    if (event.photo) {
      const photo = make("img", { alt: "" });
      photo.addEventListener("error", () => photo.remove());
      play.before(photo);
      this._url(event.photo)
        .then((url) => (photo.src = url))
        .catch(() => photo.remove());
    }
    const overlay = make("div", { className: "overlay" }, content);
    root.append(make("style", {}, POPUP_CSS), overlay);

    const remove = () => {
      window.removeEventListener("popstate", remove);
      document.removeEventListener("keydown", key);
      URL.revokeObjectURL(subtitles);
      video.pause();
      video.removeAttribute("src");
      video.load();
      host.remove();
    };
    // The back button of a phone closes the clip instead of leaving the page.
    const dismiss = () => (history.state?.imilabClip ? history.back() : remove());
    const key = (pressed) => pressed.key === "Escape" && dismiss();
    history.pushState({ ...history.state, imilabClip: true }, "");
    window.addEventListener("popstate", remove);
    document.addEventListener("keydown", key);
    close.addEventListener("click", dismiss);
    overlay.addEventListener("click", (click) => click.target === overlay && dismiss());

    document.body.append(host);
    requestAnimationFrame(() => overlay.classList.add("show"));

    const failed = () => {
      if (!host.isConnected || content.querySelector(".failed")) return;
      video.remove();
      play.remove();
      content.append(make("p", { className: "failed" }, this._text("failed")));
    };
    // Ask for the address now: browsers let a click start a video with sound
    // only when it does so at once. The video itself is not loaded before that.
    let address = null;
    let asked;
    if (event.video) {
      asked = this._url(event.video).then((url) => (address = url));
      asked.catch(() => {});
    } else {
      const label = play.lastChild;
      const saving = setTimeout(() => {
        play.disabled = true;
        label.data = this._text("saving");
      }, 500);
      asked = this._saved(event, () => host.isConnected)
        .then((id) => this._url(id))
        .then((url) => {
          clearTimeout(saving);
          address = url;
          label.data = this._text("play");
          play.disabled = false;
        });
      asked.catch(() => {
        clearTimeout(saving);
        failed();
      });
    }
    play.addEventListener("click", async () => {
      play.disabled = true;
      try {
        if (!address) await asked;
      } catch (err) {
        failed();
        return;
      }
      if (!host.isConnected) return;
      video.addEventListener("error", failed);
      video.src = address;
      play.replaceWith(video);
      video.scrollIntoView({ block: "nearest", behavior: "smooth" });
      try {
        await video.play();
      } catch (err) {
        if (err.name !== "NotAllowedError") return;
        video.muted = true;
        await video.play().catch(() => {});
      }
    });
  }
}

// Home Assistant swaps the registry of custom elements for its own while it
// starts, and forgets the cards that were there before. When this file is the
// faster one, it is run once more after that, under another address.
if (!customElements.get("home-assistant") && !customElements.get("hc-main")) {
  Promise.race([
    customElements.whenDefined("home-assistant"),
    customElements.whenDefined("hc-main"),
  ]).then(() => import(`${import.meta.url}#started`));
} else if (!customElements.get("imilab-ec2-clips-card")) {
  customElements.define("imilab-ec2-clips-card", ImilabEc2ClipsCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "imilab-ec2-clips-card",
    name: "IMILAB EC2 motion clips",
    description: "The recorded motions of the cameras; a click plays the clip.",
  });
}
