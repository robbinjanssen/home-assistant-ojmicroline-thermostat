/**
 * OJ Microline schedule card.
 *
 * Shows the weekly schedule of an OJ Microline thermostat (WD5 series, or WG4
 * series) from its schedule sensor as a timeline per day, highlighting the
 * event that is active right now. Tap a day to edit it: drag the start of an
 * event, or select one to change its time and temperature. Saving calls the
 * ojmicroline_thermostat.set_schedule action on the thermostat's climate
 * entity. Temperatures show in the unit of Home Assistant; the sensor and the
 * action use °C. Bundled with and loaded by the OJ Microline Thermostat
 * integration.
 *
 *   type: custom:ojmicroline-schedule-card
 *   entity: sensor.bathroom_schedule
 *   title: Bathroom             # optional
 *   climate_entity: climate.x   # optional, found via the device otherwise
 */

const DOMAIN = "ojmicroline_thermostat";
const DAYS = [
  "monday",
  "tuesday",
  "wednesday",
  "thursday",
  "friday",
  "saturday",
  "sunday",
];
const MAX_EVENTS = 6;
const DAY_MINUTES = 1440;
// Events start on the quarter hour, at least a quarter of an hour apart.
const STEP = 15;
// The WD5 series has six places for the events of a day, each with its own
// window of times (minutes), up to 03:00 the next day; as in schedule.py.
const SLOT_EARLIEST = [0, 30, 60, 90, 120, 240];
const SLOT_LATEST = [1320, 1350, 1380, 1410, 1440, 1620];
// 2024-01-01 was a Monday; used to get localized weekday names.
const MONDAY = Date.UTC(2024, 0, 1, 12);
// The limits of a thermostat when its climate entity does not tell, in °C.
const MIN_CELSIUS = 5;
const MAX_CELSIUS = 40;

const TEXTS = {
  en: {
    now: "Now",
    noSchedule: "No schedule",
    missing: "Entity not found",
    edit: "Edit",
    save: "Save",
    cancel: "Cancel",
    saving: "Saving…",
    add: "Add event",
    remove: "Remove",
    alsoApply: "Also apply to",
    nextDay: "next day",
    noClimate: "Thermostat not found; set climate_entity in the card.",
    until: "until",
    start: "Start time",
    temperature: "Temperature",
    lower: "Lower",
    higher: "Higher",
    hint: "Drag a line to change a time, or tap a block to edit it. The last event can be after midnight (03:00 at the latest).",
    hintWg4: "Drag a line to change a time, or tap a block to edit it. The last temperature lasts until the first event of the next day.",
    savingWg4: "Saving… the thermostat confirms within about a minute and a half.",
  },
  nl: {
    now: "Nu",
    noSchedule: "Geen schema",
    missing: "Entiteit niet gevonden",
    edit: "Bewerken",
    save: "Opslaan",
    cancel: "Annuleren",
    saving: "Opslaan…",
    add: "Moment toevoegen",
    remove: "Verwijderen",
    alsoApply: "Ook toepassen op",
    nextDay: "volgende dag",
    noClimate: "Thermostaat niet gevonden; stel climate_entity in op de kaart.",
    until: "tot",
    start: "Begintijd",
    temperature: "Temperatuur",
    lower: "Lager",
    higher: "Hoger",
    hint: "Versleep een lijn om een tijd te wijzigen, of tik op een blok om het te bewerken. Het laatste moment kan na middernacht vallen (uiterlijk 03:00).",
    hintWg4: "Versleep een lijn om een tijd te wijzigen, of tik op een blok om het te bewerken. De laatste temperatuur geldt tot het eerste moment van de volgende dag.",
    savingWg4: "Opslaan… de thermostaat bevestigt binnen ongeveer anderhalve minuut.",
  },
  pt: {
    now: "Agora",
    noSchedule: "Sem horário",
    missing: "Entidade não encontrada",
    edit: "Editar",
    save: "Guardar",
    cancel: "Cancelar",
    saving: "A guardar…",
    add: "Adicionar evento",
    remove: "Remover",
    alsoApply: "Aplicar também a",
    nextDay: "dia seguinte",
    noClimate: "Termóstato não encontrado; defina climate_entity no cartão.",
    until: "até às",
    start: "Hora de início",
    temperature: "Temperatura",
    lower: "Diminuir",
    higher: "Aumentar",
    hint: "Arraste uma linha para mudar uma hora, ou toque num bloco para o editar. O último evento pode ser depois da meia-noite (até às 03:00).",
    hintWg4: "Arraste uma linha para mudar uma hora, ou toque num bloco para o editar. A última temperatura mantém-se até ao primeiro evento do dia seguinte.",
    savingWg4: "A guardar… o termóstato confirma em cerca de um minuto e meio.",
  },
};

const escapeHtml = (value) =>
  String(value).replace(
    /[&<>"']/g,
    (char) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        char
      ],
  );

const minutesOf = (time) => {
  const [hours, minutes] = time.split(":").map(Number);
  return hours * 60 + minutes;
};

const formatMinutes = (minutes) => {
  const value = ((minutes % 1440) + 1440) % 1440;
  return `${String(Math.floor(value / 60)).padStart(2, "0")}:${String(value % 60).padStart(2, "0")}`;
};

/** The start of an event of the sensor, in minutes from 00:00 of its day. */
const startOf = (event) =>
  minutesOf(event.time) + (event.next_day ? DAY_MINUTES : 0);

/** Whether the WD5 series has a place for every event; as in schedule.py. */
const fitsSlots = (starts) => {
  let slot = -1;
  return starts.every((start, index) => {
    const last = index === 0 ? 0 : MAX_EVENTS - (starts.length - index);
    for (let next = slot + 1; next <= last; next += 1) {
      if (start >= SLOT_EARLIEST[next] && start <= SLOT_LATEST[next]) {
        slot = next;
        return true;
      }
    }
    return false;
  });
};

const nearest = (values, wanted) =>
  values.reduce((best, value) =>
    Math.abs(value - wanted) < Math.abs(best - wanted) ? value : best,
  );

const percent = (part, whole) => `${((part / whole) * 100).toFixed(3)}%`;

class OJMicrolineScheduleCard extends HTMLElement {
  static getConfigForm() {
    return {
      schema: [
        {
          name: "entity",
          required: true,
          selector: { entity: { domain: "sensor", integration: DOMAIN } },
        },
        { name: "title", selector: { text: {} } },
        {
          name: "climate_entity",
          selector: { entity: { domain: "climate", integration: DOMAIN } },
        },
      ],
    };
  }

  static getStubConfig(hass) {
    const entity = Object.keys(hass.states).find(
      (entityId) =>
        entityId.startsWith("sensor.") &&
        entityId.endsWith("_schedule") &&
        Array.isArray(hass.states[entityId].attributes.monday),
    );
    return { entity: entity || "" };
  }

  setConfig(config) {
    if (!config || !config.entity) {
      throw new Error("Please define an entity");
    }
    this._config = config;
    this._draft = null;
    this._key = undefined;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    // Never re-render while editing: it would reset the inputs.
    if (this._draft) return;
    // The highlighted event depends on the time, so also re-render when the
    // minute changes, not only when the sensor does.
    const state = hass.states[this._config.entity];
    const key = [
      state && state.last_updated,
      hass.locale && hass.locale.language,
      Math.floor(Date.now() / 60000),
    ].join("|");
    if (key !== this._key) {
      this._key = key;
      this._render();
    }
  }

  getCardSize() {
    return 6;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  connectedCallback() {
    this._timer = setInterval(() => {
      if (this._hass) this.hass = this._hass;
    }, 60000);
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  _language() {
    return (
      (this._hass &&
        ((this._hass.locale && this._hass.locale.language) || this._hass.language)) ||
      "en"
    );
  }

  _texts() {
    return TEXTS[this._language().split("-")[0]] || TEXTS.en;
  }

  _dayNames(weekday = "short") {
    const format = new Intl.DateTimeFormat(this._language(), {
      weekday,
      timeZone: "UTC",
    });
    return DAYS.map((_, index) =>
      format.format(new Date(MONDAY + index * DAY_MINUTES * 60000)),
    );
  }

  /** Whether Home Assistant shows temperatures in Fahrenheit. */
  _fahrenheit() {
    const config = this._hass && this._hass.config;
    return Boolean(
      config && config.unit_system && config.unit_system.temperature === "°F",
    );
  }

  /** A temperature of the schedule (°C) in the unit of Home Assistant. */
  _shown(celsius) {
    if (!this._fahrenheit()) return celsius;
    return Math.round((celsius * 9) / 5 * 10 + 320) / 10;
  }

  /** A temperature in the unit of Home Assistant as °C, for the action. */
  _celsius(value) {
    const number = Number(value);
    if (!this._fahrenheit()) return number;
    return Math.round(((number - 32) * 5) / 9 * 100) / 100;
  }

  /**
   * A temperature in °C, moved onto a limit of the thermostat when it is just
   * outside it: the climate entity rounds the limits in Fahrenheit, so a value
   * the input allows can be up to half a degree Fahrenheit past the real one.
   */
  _withinLimits(celsius) {
    const state = this._hass.states[this._config.entity];
    const { min_temperature: min, max_temperature: max } = state.attributes;
    const margin = this._fahrenheit() ? 0.3 : 0;
    if (typeof min === "number" && celsius < min && min - celsius <= margin) return min;
    if (typeof max === "number" && celsius > max && celsius - max <= margin) return max;
    return celsius;
  }

  _unit() {
    return this._fahrenheit() ? "°F" : "°C";
  }

  /** The lowest and highest temperature in the unit of Home Assistant. */
  _limits() {
    const climate = this._climateEntity();
    const state = climate && this._hass.states[climate];
    const attributes = (state && state.attributes) || {};
    return {
      min: attributes.min_temp !== undefined ? attributes.min_temp : this._shown(MIN_CELSIUS),
      max: attributes.max_temp !== undefined ? attributes.max_temp : this._shown(MAX_CELSIUS),
      step: this._fahrenheit() ? 1 : 0.5,
    };
  }

  /** Whether the schedule is of a WG4 thermostat, whose rules differ. */
  _wg4() {
    const state = this._hass && this._hass.states[this._config.entity];
    return Boolean(state && state.attributes.series === "wg4");
  }

  _formatTemperature(celsius) {
    return `${new Intl.NumberFormat(this._language(), { maximumFractionDigits: 1 }).format(this._shown(celsius))}°`;
  }

  /** The climate entity to call set_schedule on. */
  _climateEntity() {
    if (this._config.climate_entity) return this._config.climate_entity;
    const entities = (this._hass && this._hass.entities) || {};
    const sensor = entities[this._config.entity];
    if (!sensor || !sensor.device_id) return undefined;
    return Object.keys(entities).find(
      (entityId) =>
        entityId.startsWith("climate.") &&
        entities[entityId].device_id === sensor.device_id,
    );
  }

  /** Return [dayIndex, eventIndex] of the event that is active now. */
  _activeEvent(schedule, now) {
    const today = (now.getDay() + 6) % 7;
    const yesterday = (today + 6) % 7;
    const minutes = now.getHours() * 60 + now.getMinutes();
    let active = null;
    let activeStart = -Infinity;
    for (const [day, offset] of [
      [yesterday, -DAY_MINUTES],
      [today, 0],
    ]) {
      (schedule[DAYS[day]] || []).forEach((event, index) => {
        const start = startOf(event) + offset;
        if (start <= minutes && start >= activeStart) {
          active = [day, index];
          activeStart = start;
        }
      });
    }
    return active;
  }

  /**
   * The events per weekday as { start, celsius }, start in minutes from 00:00
   * of that day. While editing, the days being edited have the draft's events.
   */
  _week() {
    const { attributes } = this._hass.states[this._config.entity];
    const draft = this._draft;
    const edited =
      draft &&
      draft.events.map((event) => ({
        start: event.start,
        celsius: this._draftCelsius(event),
      }));
    return DAYS.map((day, index) =>
      draft && draft.days.has(index)
        ? edited
        : (attributes[day] || []).map((event) => ({
            start: startOf(event),
            celsius: event.temperature,
          })),
    );
  }

  /**
   * What applies on a day from 00:00 until the end (minutes). An event lasts
   * until the next one, so a day starts with the last event of the day before.
   */
  _blocks(week, dayIndex, end) {
    const events = [];
    for (let offset = -7; offset <= 1; offset += 1) {
      const day = (dayIndex + offset + 7) % 7;
      week[day].forEach((event, index) =>
        events.push({ ...event, start: event.start + offset * DAY_MINUTES, offset, day, index }),
      );
    }
    events.sort((a, b) => a.start - b.start);
    return events
      .map((event, index) => ({
        ...event,
        end: index + 1 < events.length ? Math.min(events[index + 1].start, end) : end,
      }))
      .filter((block) => block.end > Math.max(block.start, 0));
  }

  // --- Editing ---------------------------------------------------------

  _startEdit(dayIndex) {
    const state = this._hass.states[this._config.entity];
    // An event keeps its exact °C value unless its temperature is changed:
    // shown in Fahrenheit, it is rounded.
    const draftEvent = (start, celsius) => {
      const shown = String(this._shown(celsius));
      return { start, temperature: shown, shown, celsius };
    };
    const events = (state.attributes[DAYS[dayIndex]] || []).map((event) =>
      draftEvent(startOf(event), event.temperature),
    );
    this._draft = {
      day: dayIndex,
      events: events.length ? events : [draftEvent(7 * 60, 20)],
      selected: 0,
      days: new Set([dayIndex]),
      error: "",
      saving: false,
    };
    this._render();
  }

  _stopEdit() {
    this._draft = null;
    this._key = undefined;
    if (this._hass) this.hass = this._hass;
  }

  /** The temperature of an event of the draft in °C, as it is saved. */
  _draftCelsius(event) {
    return String(event.temperature) === event.shown
      ? event.celsius
      : this._withinLimits(this._celsius(event.temperature));
  }

  /** The end of the timeline of the editor, in minutes. */
  _editorEnd() {
    return this._wg4() ? DAY_MINUTES : SLOT_LATEST[MAX_EVENTS - 1];
  }

  /**
   * Whether an event after midnight stays clear of the first event of the day
   * after it, for every day the draft is for. Only looks at the side of the
   * event that moves: what another event does wrong should not block it.
   */
  _clearOfOtherDays(starts, index) {
    const { days } = this._draft;
    const week = this._week();
    const startsOn = (day) =>
      days.has(day) ? starts : week[day].map((event) => event.start);
    const clear = (day) => {
      const before = startsOn(day);
      const after = startsOn((day + 1) % 7);
      return (
        !before.length ||
        !after.length ||
        before[before.length - 1] + STEP <= after[0] + DAY_MINUTES
      );
    };
    return [...days].every(
      (day) =>
        (index > 0 || clear((day + 6) % 7)) &&
        (index < starts.length - 1 || clear(day)),
    );
  }

  /** The times an event can move to while the others stay where they are. */
  _possibleStarts(starts, index) {
    const wg4 = this._wg4();
    const first = index > 0 ? starts[index - 1] + STEP : 0;
    const last =
      index < starts.length - 1
        ? starts[index + 1] - STEP
        : wg4
          ? DAY_MINUTES - STEP
          : this._editorEnd();
    const possible = [];
    for (let start = Math.ceil(first / STEP) * STEP; start <= last; start += STEP) {
      const moved = starts.map((other, at) => (at === index ? start : other));
      if (wg4 || (fitsSlots(moved) && this._clearOfOtherDays(moved, index))) {
        possible.push(start);
      }
    }
    return possible;
  }

  /** Move an event to the possible time nearest to the wanted one. */
  _moveEvent(index, wanted) {
    const { events } = this._draft;
    const possible = this._possibleStarts(
      events.map((event) => event.start),
      index,
    );
    if (possible.length) events[index].start = nearest(possible, wanted);
    this._updateEditor();
  }

  /**
   * Take over a typed time. While typing, only a time that is possible: 1 on
   * the way to 17:00 is not. When done, the possible time nearest to it.
   */
  _typeStart(value, done) {
    const { events, selected } = this._draft;
    const possible = this._possibleStarts(
      events.map((event) => event.start),
      selected,
    );
    if (value && possible.length) {
      // The time can also be the one after midnight.
      const wanted = [minutesOf(value), minutesOf(value) + DAY_MINUTES];
      const exact = wanted.find((start) => possible.includes(start));
      if (exact !== undefined) {
        events[selected].start = exact;
      } else if (done) {
        const [today, tomorrow] = wanted.map((start) => nearest(possible, start));
        events[selected].start =
          Math.abs(today - wanted[0]) <= Math.abs(tomorrow - wanted[1]) ? today : tomorrow;
      }
    }
    this._updateEditor(done);
  }

  _typeTemperature(value, done) {
    const event = this._draft.events[this._draft.selected];
    if (value !== "") event.temperature = value;
    if (done && String(event.temperature) !== event.shown) {
      const { min, max } = this._limits();
      event.temperature = String(Math.min(Math.max(Number(event.temperature), min), max));
    }
    this._updateEditor(done);
  }

  /** Change the temperature to the next (1) or previous (-1) whole step. */
  _stepTemperature(direction) {
    const event = this._draft.events[this._draft.selected];
    const { min, max, step } = this._limits();
    const steps = Number(event.temperature) / step;
    const next = (direction > 0 ? Math.floor(steps + 1e-6) + 1 : Math.ceil(steps - 1e-6) - 1) * step;
    event.temperature = String(Math.min(Math.max(next, min), max));
    this._updateEditor(true);
  }

  _selectEvent(index) {
    this._draft.selected = index;
    this._updateEditor(true);
  }

  /**
   * Where a new event goes: halfway the selected event, or else halfway the
   * first event that has room for one.
   */
  _placeForEvent() {
    const { events, selected } = this._draft;
    if (events.length >= MAX_EVENTS) return null;
    const starts = events.map((event) => event.start);
    for (const after of [selected, ...starts.keys()]) {
      const start = starts[after];
      const end =
        after + 1 < starts.length
          ? starts[after + 1]
          : start < DAY_MINUTES - STEP
            ? DAY_MINUTES
            : this._editorEnd();
      const wanted = start + Math.round((end - start) / 2 / STEP) * STEP;
      const added = [...starts.slice(0, after + 1), wanted, ...starts.slice(after + 1)];
      const possible = this._possibleStarts(added, after + 1);
      if (possible.length) return { index: after + 1, start: nearest(possible, wanted) };
    }
    return null;
  }

  _addEvent() {
    const place = this._placeForEvent();
    if (!place) return;
    const { events } = this._draft;
    events.splice(place.index, 0, { ...events[place.index - 1], start: place.start });
    this._draft.selected = place.index;
    this._render();
    this._focusHandle();
  }

  _removeEvent() {
    const { events, selected } = this._draft;
    if (events.length <= 1) return;
    events.splice(selected, 1);
    this._draft.selected = Math.max(selected - 1, 0);
    this._render();
    this._focusHandle();
  }

  _focusHandle() {
    const handle = this.shadowRoot.querySelector(".handle.selected");
    if (handle) handle.focus({ preventScroll: true });
  }

  async _save() {
    const draft = this._draft;
    const climate = this._climateEntity();
    if (!climate) {
      draft.error = this._texts().noClimate;
      this._render();
      return;
    }
    draft.saving = true;
    draft.error = "";
    this._render();
    try {
      await this._hass.callService(
        DOMAIN,
        "set_schedule",
        {
          days: DAYS.filter((_, index) => draft.days.has(index)),
          events: draft.events.map((event) => ({
            time: formatMinutes(event.start),
            temperature: this._draftCelsius(event),
          })),
        },
        { entity_id: climate },
      );
      this._stopEdit();
    } catch (error) {
      draft.saving = false;
      draft.error = (error && error.message) || String(error);
      this._render();
    }
  }

  _toggleDay(index, checked) {
    if (checked) this._draft.days.add(index);
    else this._draft.days.delete(index);
    this._updateEditor();
  }

  _onHandleKey(index, event) {
    const { start } = this._draft.events[index];
    const moves = {
      ArrowLeft: start - STEP,
      ArrowDown: start - STEP,
      ArrowRight: start + STEP,
      ArrowUp: start + STEP,
      PageDown: start - 60,
      PageUp: start + 60,
      Home: 0,
      End: this._editorEnd(),
    };
    if (event.key in moves) this._moveEvent(index, moves[event.key]);
    else if (event.key === "Delete" || event.key === "Backspace") this._removeEvent();
    else return;
    event.preventDefault();
    event.stopPropagation();
  }

  /** Drag the start of an event along the timeline. */
  _onHandleDown(event) {
    if (event.button) return;
    const track = this.shadowRoot.querySelector(".editor .track").getBoundingClientRect();
    const minutesAt = (x) => ((x - track.left) / track.width) * this._editorEnd();
    // The handles of events close together overlap: take the nearest one.
    const starts = this._draft.events.map((item) => item.start);
    const index = starts.indexOf(nearest(starts, minutesAt(event.clientX)));
    const handle = this.shadowRoot.querySelectorAll(".handle")[index];
    // Where the handle was taken, so that it does not jump to the pointer.
    const grip = starts[index] - minutesAt(event.clientX);
    // Focus first: it takes over what is still being typed.
    handle.focus({ preventScroll: true });
    this._selectEvent(index);
    handle.setPointerCapture(event.pointerId);
    handle.classList.add("dragging");
    handle.onpointermove = (move) =>
      this._moveEvent(index, minutesAt(move.clientX) + grip);
    handle.onlostpointercapture = () => {
      handle.onpointermove = null;
      handle.classList.remove("dragging");
    };
  }

  /** Select the event under the pointer. */
  _onTrackClick(track, event) {
    const box = track.getBoundingClientRect();
    const minutes = ((event.clientX - box.left) / box.width) * this._editorEnd();
    const { events } = this._draft;
    for (let index = events.length - 1; index >= 0; index -= 1) {
      if (events[index].start <= minutes) {
        this._selectEvent(index);
        return;
      }
    }
  }

  // --- Rendering -------------------------------------------------------

  _render() {
    if (!this._config) return;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });

    const texts = this._texts();
    const state = this._hass && this._hass.states[this._config.entity];
    const title =
      this._config.title !== undefined
        ? this._config.title
        : state
          ? (state.attributes.friendly_name || "").replace(/ schedule$/i, "")
          : "";

    let current = "";
    let body = "";
    if (!this._hass) {
      body = "";
    } else if (!state) {
      body = `<div class="message">${escapeHtml(texts.missing)}: ${escapeHtml(this._config.entity)}</div>`;
    } else if (!Array.isArray(state.attributes.monday)) {
      body = `<div class="message">${escapeHtml(texts.noSchedule)}</div>`;
    } else if (this._draft) {
      body = this._editorHtml(texts);
    } else {
      const now = new Date();
      const active = this._activeEvent(state.attributes, now);
      if (active) {
        const temperature = state.attributes[DAYS[active[0]]][active[1]].temperature;
        current = `<div class="now">${escapeHtml(texts.now)}: <b>${escapeHtml(this._formatTemperature(temperature))}</b></div>`;
      }
      body = this._scheduleHtml(state.attributes, now, active, texts);
    }

    this.shadowRoot.innerHTML = `
      <style>${STYLE}</style>
      <ha-card>
        <div class="header">
          <div class="title">${escapeHtml(title)}</div>
          ${current}
        </div>
        ${body}
      </ha-card>`;
    this._bind();
  }

  _scheduleHtml(schedule, now, active, texts) {
    const today = (now.getDay() + 6) % 7;
    const minutes = now.getHours() * 60 + now.getMinutes();
    const names = this._dayNames();
    const longNames = this._dayNames("long");
    const week = this._week();
    const rows = DAYS.map((day, dayIndex) => {
      const events = (schedule[day] || [])
        .map(
          (event) =>
            `${event.time}${event.next_day ? ` (${texts.nextDay})` : ""} ${this._formatTemperature(event.temperature)}`,
        )
        .join(", ");
      const label = `${texts.edit} ${longNames[dayIndex]}: ${events || texts.noSchedule}`;
      // The active event can have started yesterday; it is active today only.
      const isActive = (block) =>
        dayIndex === today &&
        active &&
        block.offset <= 0 &&
        block.day === active[0] &&
        block.index === active[1] &&
        block.start <= minutes &&
        block.end > minutes;
      return `<button class="row${dayIndex === today ? " today" : ""}" data-action="edit" data-day="${dayIndex}"
          title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}">
        <span class="day">${escapeHtml(names[dayIndex])}</span>
        <span class="track">
          ${this._blocksHtml(week, dayIndex, DAY_MINUTES, (block) => (isActive(block) ? "active" : ""))}
          ${dayIndex === today ? `<span class="now-line" style="left:${percent(minutes, DAY_MINUTES)}"></span>` : ""}
        </span>
      </button>`;
    }).join("");
    return `<div class="rows">
      <div class="axis-row" aria-hidden="true"><span class="day"></span>${this._axisHtml(DAY_MINUTES)}</div>
      ${rows}
    </div>`;
  }

  _axisHtml(end) {
    const labels = [0, 6, 12, 18, 24].map(
      (hour) =>
        `<span class="${hour * 60 === end ? "last" : hour ? "" : "first"}"
          style="left:${percent(hour * 60, end)}">${String(hour).padStart(2, "0")}:00</span>`,
    );
    if (end > DAY_MINUTES) {
      labels.push(`<span class="last extra" style="left:100%">${formatMinutes(end)}</span>`);
    }
    return `<div class="axis">${labels.join("")}</div>`;
  }

  /** The blocks of a day, the warmer the stronger their color. */
  _blocksHtml(week, dayIndex, end, classOf) {
    const temperatures = week.flat().map((event) => event.celsius);
    const low = Math.min(...temperatures);
    const high = Math.max(...temperatures);
    return this._blocks(week, dayIndex, end)
      .map((block) => {
        const start = Math.max(block.start, 0);
        const warmth = high > low ? (block.celsius - low) / (high - low) : 0.5;
        const time =
          block.start >= 0 ? `<small>${formatMinutes(block.start)}</small>` : "";
        return `<span class="block ${classOf(block)}" style="left:${percent(start, end)};width:${percent(block.end - start, end)};--warmth:${(0.1 + 0.4 * warmth).toFixed(2)}">
          <b>${escapeHtml(this._formatTemperature(block.celsius))}</b>${time}
        </span>`;
      })
      .join("");
  }

  _editorHtml(texts) {
    const draft = this._draft;
    const longNames = this._dayNames("long");
    const shortNames = this._dayNames();
    const limits = this._limits();
    const wg4 = this._wg4();
    const end = this._editorEnd();
    const disabled = draft.saving ? "disabled" : "";
    const handles = draft.events
      .map(
        (_, index) => `<div class="handle" role="slider" tabindex="${draft.saving ? -1 : 0}"
          aria-label="${escapeHtml(texts.start)}" aria-valuemin="0" aria-valuemax="${end}"
          ${draft.saving ? 'aria-disabled="true"' : ""}><span class="bubble"></span></div>`,
      )
      .join("");
    const days = DAYS.map(
      (_, index) => `<label class="day-toggle">
        <input type="checkbox" data-day="${index}"
          ${draft.days.has(index) ? "checked" : ""} ${index === draft.day ? "disabled" : disabled}>
        <span>${escapeHtml(shortNames[index])}</span>
      </label>`,
    ).join("");
    return `<div class="editor">
      <div class="editor-title">${escapeHtml(longNames[draft.day])}</div>
      <div class="timeline${draft.saving ? " saving" : ""}">
        ${this._axisHtml(end)}
        <div class="track">
          <div class="blocks"></div>
          ${wg4 ? "" : `<span class="midnight" style="left:${percent(DAY_MINUTES, end)}"></span>`}
          ${handles}
        </div>
      </div>
      <div class="selected-event">
        <span class="group">
          <input type="time" step="900" data-field="start" aria-label="${escapeHtml(texts.start)}" ${disabled}>
          <span class="until"></span>
        </span>
        <span class="group">
          <button class="round" data-action="lower" title="${escapeHtml(texts.lower)}" aria-label="${escapeHtml(texts.lower)}" ${disabled}>−</button>
          <input type="number" min="${escapeHtml(limits.min)}" max="${escapeHtml(limits.max)}" step="${limits.step}"
            data-field="temperature" aria-label="${escapeHtml(texts.temperature)}" ${disabled}>
          <span class="unit">${escapeHtml(this._unit())}</span>
          <button class="round" data-action="higher" title="${escapeHtml(texts.higher)}" aria-label="${escapeHtml(texts.higher)}" ${disabled}>+</button>
        </span>
      </div>
      <div class="event-actions">
        <button class="text" data-action="add"></button>
        <button class="text danger" data-action="remove">${escapeHtml(texts.remove)}</button>
      </div>
      <div class="hint">${escapeHtml(wg4 ? texts.hintWg4 : texts.hint)}</div>
      <div class="also">${escapeHtml(texts.alsoApply)}:</div>
      <div class="day-toggles">${days}</div>
      ${draft.saving && wg4 ? `<div class="hint">${escapeHtml(texts.savingWg4)}</div>` : ""}
      ${draft.error ? `<div class="error" role="alert">${escapeHtml(draft.error)}</div>` : ""}
      <div class="actions">
        <button class="text" data-action="cancel" ${disabled}>${escapeHtml(texts.cancel)}</button>
        <button class="primary" data-action="save" ${disabled}>
          ${escapeHtml(draft.saving ? texts.saving : texts.save)}</button>
      </div>
    </div>`;
  }

  /**
   * Show the draft in the editor that is there. Rendering it again would end a
   * drag and lose the focus. An input that has the focus keeps what is typed,
   * unless inputs is true.
   */
  _updateEditor(inputs = false) {
    const root = this.shadowRoot;
    const draft = this._draft;
    const texts = this._texts();
    const end = this._editorEnd();
    const blocks = this._blocks(this._week(), draft.day, end);
    const time = (start) =>
      `${formatMinutes(start)}${start >= DAY_MINUTES ? ` (${texts.nextDay})` : ""}`;

    root.querySelector(".blocks").innerHTML = this._blocksHtml(
      this._week(),
      draft.day,
      end,
      (block) =>
        block.offset ? "other-day" : block.index === draft.selected ? "selected" : "",
    );
    root.querySelectorAll(".handle").forEach((handle, index) => {
      const event = draft.events[index];
      handle.style.left = percent(event.start, end);
      handle.classList.toggle("selected", index === draft.selected);
      handle.setAttribute("aria-valuenow", event.start);
      handle.setAttribute(
        "aria-valuetext",
        `${time(event.start)}, ${this._formatTemperature(this._draftCelsius(event))}`,
      );
      handle.querySelector(".bubble").textContent = formatMinutes(event.start);
    });

    const selected = draft.events[draft.selected];
    const show = (field, value) => {
      const input = root.querySelector(`[data-field=${field}]`);
      if (inputs || root.activeElement !== input) input.value = value;
    };
    show("start", formatMinutes(selected.start));
    show("temperature", selected.temperature);
    const block = blocks.find((item) => !item.offset && item.index === draft.selected);
    // The last event lasts until the first one of the next day.
    const next = draft.events[draft.selected + 1];
    const nextDay = this._week()[(draft.day + 1) % 7][0];
    const until = next ? next.start : nextDay ? nextDay.start + DAY_MINUTES : undefined;
    const startsNextDay = selected.start >= DAY_MINUTES ? `(${texts.nextDay}) ` : "";
    root.querySelector(".until").textContent =
      block && until !== undefined ? `${startsNextDay}${texts.until} ${formatMinutes(until)}` : startsNextDay;

    const add = root.querySelector("[data-action=add]");
    add.textContent = `+ ${texts.add} (${draft.events.length}/${MAX_EVENTS})`;
    add.disabled = draft.saving || !this._placeForEvent();
    root.querySelector("[data-action=remove]").disabled =
      draft.saving || draft.events.length <= 1;
  }

  _bind() {
    const root = this.shadowRoot;
    const title = root.querySelector(".title");
    if (title) {
      title.onclick = () =>
        this.dispatchEvent(
          new CustomEvent("hass-more-info", {
            detail: { entityId: this._config.entity },
            bubbles: true,
            composed: true,
          }),
        );
    }
    root.querySelectorAll("[data-action]").forEach((element) => {
      element.onclick = (event) => {
        event.stopPropagation();
        const { action, day } = element.dataset;
        if (action === "edit") this._startEdit(Number(day));
        else if (action === "add") this._addEvent();
        else if (action === "remove") this._removeEvent();
        else if (action === "lower") this._stepTemperature(-1);
        else if (action === "higher") this._stepTemperature(1);
        else if (action === "cancel") this._stopEdit();
        else if (action === "save") this._save();
      };
    });
    if (!root.querySelector(".editor")) return;

    this._updateEditor(true);
    root.querySelectorAll("input[data-day]").forEach((input) => {
      input.onchange = () => this._toggleDay(Number(input.dataset.day), input.checked);
    });
    if (this._draft.saving) return;
    const start = root.querySelector("[data-field=start]");
    start.oninput = () => this._typeStart(start.value, false);
    start.onblur = () => this._draft && this._typeStart(start.value, true);
    const temperature = root.querySelector("[data-field=temperature]");
    temperature.oninput = () => this._typeTemperature(temperature.value, false);
    temperature.onblur = () => this._draft && this._typeTemperature(temperature.value, true);
    const track = root.querySelector(".editor .track");
    track.onclick = (event) => {
      if (!event.target.closest(".handle")) this._onTrackClick(track, event);
    };
    root.querySelectorAll(".handle").forEach((handle, index) => {
      handle.onfocus = () => this._selectEvent(index);
      handle.onkeydown = (event) => this._onHandleKey(index, event);
      handle.onpointerdown = (event) => this._onHandleDown(event);
    });
  }
}

const STYLE = `
  ha-card { padding: 16px; }
  .header { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; margin-bottom: 12px; }
  .title { font-size: 1.2em; font-weight: 500; color: var(--primary-text-color); cursor: pointer; }
  .now { color: var(--secondary-text-color); white-space: nowrap; }
  .now b { color: var(--primary-text-color); }
  .rows { display: flex; flex-direction: column; gap: 2px; }
  .axis-row { display: flex; gap: 8px; }
  .axis-row .axis { flex: 1; }
  .axis { position: relative; height: 1.3em; font-size: 0.75em; color: var(--secondary-text-color);
    font-variant-numeric: tabular-nums; direction: ltr; container-type: inline-size; }
  .axis span { position: absolute; transform: translateX(-50%); }
  .axis .first { transform: none; }
  .axis .last { transform: translateX(-100%); }
  @container (max-width: 520px) { .axis .extra { display: none; } }
  .row { display: flex; align-items: center; gap: 8px; padding: 3px 0; border-radius: 8px;
    border: none; background: none; font: inherit; color: inherit; text-align: start; cursor: pointer; width: 100%; }
  .row:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 1px; }
  .day { width: 2.8em; flex: none; color: var(--secondary-text-color); text-transform: capitalize; }
  .axis-row .day { font-size: 1em; }
  .row.today .day { color: var(--primary-text-color); font-weight: 500; }
  .row:hover .day { color: var(--primary-color); }
  .track { position: relative; display: block; flex: 1; height: 36px; border-radius: 6px;
    background: var(--secondary-background-color); direction: ltr; }
  .block { position: absolute; top: 0; bottom: 0; display: flex; flex-direction: column; align-items: center;
    justify-content: center; overflow: hidden; box-sizing: border-box; line-height: 1.15; white-space: nowrap;
    container-type: inline-size; }
  .block::before, .block::after { content: ""; position: absolute; inset: 0 1px; border-radius: 6px; }
  .block::before { background: var(--state-climate-heat-color, #ff8100); opacity: var(--warmth); }
  .block.active::after, .block.selected::after { box-shadow: inset 0 0 0 2px var(--primary-color); }
  .block b { position: relative; font-size: 0.9em; font-weight: 500; color: var(--primary-text-color); }
  .block small { position: relative; font-size: 0.7em; color: var(--primary-text-color); opacity: .75;
    font-variant-numeric: tabular-nums; }
  @container (max-width: 23px) { .block b { display: none; } }
  @container (max-width: 33px) { .block small { display: none; } }
  .now-line { position: absolute; top: -2px; bottom: -2px; width: 2px; margin-left: -1px; border-radius: 1px;
    background: var(--primary-text-color); }
  .message { color: var(--secondary-text-color); }
  .editor { display: flex; flex-direction: column; gap: 8px; }
  .editor-title { font-weight: 500; color: var(--primary-text-color); text-transform: capitalize; }
  .editor .track { height: 48px; cursor: pointer; margin-top: 2px; }
  .timeline.saving { opacity: .5; pointer-events: none; }
  .blocks { position: absolute; inset: 0; pointer-events: none; }
  .block.other-day { opacity: .5; }
  .midnight { position: absolute; top: 0; bottom: 0; width: 1px; pointer-events: none;
    background: linear-gradient(var(--secondary-text-color) 7px, transparent 7px calc(100% - 7px), var(--secondary-text-color) calc(100% - 7px)); }
  .handle { position: absolute; top: -4px; bottom: -4px; width: 24px; margin-left: -12px; cursor: ew-resize;
    touch-action: none; outline: none; }
  .handle::before { content: ""; position: absolute; top: 0; bottom: 0; left: 10px; width: 4px; border-radius: 2px;
    background: var(--secondary-text-color); box-shadow: 0 0 0 1px var(--card-background-color, #fff); }
  .handle.selected { z-index: 1; }
  .handle.selected::before { background: var(--primary-color); }
  .handle:focus-visible::before { box-shadow: 0 0 0 1px var(--card-background-color, #fff), 0 0 0 3px var(--primary-color); }
  .bubble { display: none; position: absolute; bottom: 100%; left: 50%; transform: translateX(-50%); padding: 2px 6px;
    border-radius: 6px; font-size: 0.85em; font-variant-numeric: tabular-nums;
    background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .handle.dragging .bubble, .handle:focus-visible .bubble { display: block; }
  .selected-event { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px 16px; margin-top: 4px; }
  .group { display: inline-flex; align-items: center; gap: 8px; }
  .until { color: var(--secondary-text-color); font-variant-numeric: tabular-nums; }
  .event-actions { display: flex; justify-content: space-between; gap: 16px; }
  .unit { color: var(--secondary-text-color); }
  input[type=time], input[type=number] { font: inherit; color: var(--primary-text-color);
    background: var(--secondary-background-color); border: 1px solid var(--divider-color);
    border-radius: 6px; padding: 4px 6px; }
  input[type=number] { width: 4.5em; }
  button { font: inherit; cursor: pointer; }
  button:disabled { cursor: default; opacity: .5; }
  button.round { width: 32px; height: 32px; padding: 0; border: 1px solid var(--divider-color); border-radius: 50%;
    background: none; color: var(--primary-text-color); font-size: 1.2em; line-height: 1; }
  button.round:hover:not(:disabled) { background: var(--secondary-background-color); }
  button.text { align-self: flex-start; border: none; background: none; color: var(--primary-color); padding: 4px 0; }
  button.text.danger { color: var(--error-color, #db4437); }
  button.primary { border: none; border-radius: 6px; padding: 6px 16px;
    background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .hint, .also { font-size: 0.85em; color: var(--secondary-text-color); }
  .day-toggles { display: flex; flex-wrap: wrap; gap: 6px; }
  .day-toggle { position: relative; text-transform: capitalize; color: var(--primary-text-color); }
  .day-toggle input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: pointer; }
  .day-toggle input:disabled { cursor: default; }
  .day-toggle span { display: block; padding: 4px 10px; border: 1px solid var(--divider-color); border-radius: 8px; }
  .day-toggle input:checked + span { background: var(--primary-color); border-color: var(--primary-color);
    color: var(--text-primary-color, #fff); }
  .day-toggle input:focus-visible + span { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .error { color: var(--error-color, #db4437); font-size: 0.9em; }
  .actions { display: flex; justify-content: flex-end; align-items: center; gap: 16px; }
`;

if (!customElements.get("ojmicroline-schedule-card")) {
  customElements.define("ojmicroline-schedule-card", OJMicrolineScheduleCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "ojmicroline-schedule-card",
    name: "OJ Microline schedule",
    description: "The weekly schedule of an OJ Microline thermostat, editable per day.",
    preview: true,
    documentationURL:
      "https://github.com/robbinjanssen/home-assistant-ojmicroline-thermostat",
  });
}
