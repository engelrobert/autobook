// The button that stops a long step. It gets the job from poll() (option `stop`), which then throws Stopped.

import { api } from "./api.js";
import { el, toast } from "./dom.js";
import { t } from "./i18n.js";

export function stopButton(cls = "btn ghost") {
  let job = null, asked = false;
  const draw = () => {
    b.disabled = asked || !job?.can_stop;
    b.textContent = t(asked ? "stop.working" : "dialog.cancel");
  };
  const b = el("button", { class: `${cls} stop`, type: "button", onclick: async () => {
    asked = true;
    draw();
    try {
      asked = (await api("POST", `/api/job/${job.id}/stop`)).stopping;
      if (!asked) toast(t("stop.late"));
    } catch (e) {
      asked = false;
      toast(t("err.short", { msg: e.message }));
    }
    draw();
  } });
  b.follow = j => {
    if (job && job.id !== j.id) asked = false;
    job = j;
    asked = asked || j.stopping;
    draw();
  };
  draw();
  return b;
}
