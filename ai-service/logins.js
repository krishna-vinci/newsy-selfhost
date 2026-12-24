import { randomUUID } from "node:crypto";

const SESSION_MS = 15 * 60 * 1000;
const FIRST_STEP_MS = 20_000;

// Sign-ins in progress. A finished credential is handed out once and never stored here.
export class Logins {
  sessions = new Map();

  constructor({ firstStepMs = FIRST_STEP_MS } = {}) {
    this.firstStepMs = firstStepMs;
  }

  /** `run(interaction)` performs the sign-in and resolves with the credential. */
  async start({ owner, provider, run }) {
    for (const session of this.sessions.values()) {
      if (session.owner === owner) this.end(session);
    }
    const session = { id: randomUUID(), owner, provider, state: "pending", step: {}, abort: new AbortController() };
    session.timer = setTimeout(() => this.end(session), SESSION_MS);
    session.timer.unref();
    this.sessions.set(session.id, session);

    const firstStep = new Promise((resolve) => {
      session.ready = resolve;
      setTimeout(resolve, this.firstStepMs).unref();
    });
    run({
      signal: session.abort.signal,
      notify: (event) => {
        if (event.type === "auth_url") session.step = { url: event.url };
        else if (event.type === "device_code") session.step = { url: event.verificationUri, code: event.userCode };
        else return;
        session.ready();
      },
      prompt: (prompt) => this.answer(session, prompt),
    })
      .then((credential) => Object.assign(session, { state: "done", credential }))
      .catch((error) => Object.assign(session, { state: "error", message: loginError(error) }))
      .finally(() => {
        session.settled?.();
        session.ready();
      });
    await firstStep;
    return this.view(session);
  }

  answer(session, prompt) {
    // Optional questions, such as a GitHub Enterprise address, take their default.
    if (prompt.type === "select") return Promise.resolve(prompt.default ?? prompt.options[0].id);
    if (prompt.type === "text") return Promise.resolve("");
    return new Promise((resolve, reject) => {
      session.input = resolve;
      prompt.signal?.addEventListener("abort", () => reject(new Error("Login cancelled")), { once: true });
    });
  }

  get(id, owner) {
    const session = this.sessions.get(id);
    return session?.owner === owner ? session : undefined;
  }

  /** The current state; `value` is what the user pasted. */
  async poll(session, value) {
    if (value && session.input && session.state === "pending") {
      const settled = new Promise((resolve) => {
        session.settled = resolve;
        setTimeout(resolve, this.firstStepMs).unref();
      });
      session.input(value);
      session.input = undefined;
      await settled;
    }
    const view = this.view(session);
    if (session.state !== "pending") this.end(session);
    return view;
  }

  view({ id, provider, state, step, message, credential }) {
    return { id, provider, state, ...step, ...(message && { message }), ...(credential && { credential }) };
  }

  end(session) {
    clearTimeout(session.timer);
    this.sessions.delete(session.id);
    session.abort.abort();
  }
}

function loginError(error) {
  const message = error instanceof Error ? error.message : "";
  if (/port \d+ is in use/i.test(message)) return "Another sign-in is in progress. Try again in a few minutes.";
  if (/state|authorization code|redirect|callback|full address/i.test(message) && !/\(\d{3}\)/.test(message)) {
    return "That address did not match this sign-in. Start again and paste the full address.";
  }
  if (/denied/i.test(message)) return "The sign-in was denied.";
  if (/expired|timed out/i.test(message)) return "The sign-in expired. Start again.";
  return "The provider did not complete the sign-in. Try again.";
}
