(() => {
  const page = document.querySelector("[data-bluetooth-page]");
  const token = document.querySelector('meta[name="chapter-csrf-token"]').content;
  const speakerList = page.querySelector("[data-speaker-list]");
  const receiverStatus = page.querySelector("[data-receiver-status]");
  const speakerStatus = page.querySelector("[data-speaker-status]");
  const feedback = page.querySelector("[data-bluetooth-feedback]");
  const actions = Object.fromEntries(
    [...page.querySelectorAll("[data-bluetooth-action]")].map(button => [button.dataset.bluetoothAction, button])
  );
  let current = {};
  let speakerKey = "";
  let loading = false;
  let sending = false;
  let request = "";
  let receiptDeadline = 0;
  let statusUnavailable = false;

  function text(node, value) {
    if (node.textContent !== value) node.textContent = value;
  }

  function showFeedback(message) {
    text(feedback, message);
    feedback.hidden = !message;
  }

  function speakerButton(action, label, device) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.dataset.bluetoothAction = action;
    button.dataset.address = device.address;
    button.setAttribute("aria-label", label + " " + device.name);
    button.textContent = label;
    return button;
  }

  function renderSpeakerList(devices, disabled) {
    const key = JSON.stringify(devices);
    if (speakerKey !== key) {
      const focused = speakerList.contains(document.activeElement) ? document.activeElement.dataset.address : "";
      speakerKey = key;
      speakerList.replaceChildren();
      for (const device of devices) {
        const row = document.createElement("li");
        row.className = "bluetooth-device";
        const heading = document.createElement("span");
        const name = document.createElement("strong");
        name.textContent = device.name;
        const status = document.createElement("small");
        status.className = "muted";
        status.textContent = device.connected ? "Connected" : device.paired ? "Paired" : "Nearby";
        heading.append(name, " ", status);
        const buttons = document.createElement("div");
        buttons.className = "form-footer";
        const connect = device.connected ? "Use speaker" : device.paired ? "Connect" : "Pair and connect";
        buttons.append(speakerButton("speaker_connect", connect, device));
        if (device.connected) buttons.append(speakerButton("speaker_disconnect", "Disconnect", device));
        row.append(heading, buttons);
        speakerList.append(row);
      }
      if (focused && !disabled) {
        [...speakerList.querySelectorAll("button")].find(button => button.dataset.address === focused)?.focus();
      }
    }
    for (const button of speakerList.querySelectorAll("button")) button.disabled = disabled;
  }

  function render() {
    const receiver = current.receiver ?? {};
    const speakers = current.speakers ?? {};
    const ready = Boolean(current.receiver);
    const pending = sending || Boolean(request);
    const busy = Boolean(speakers.scanning || speakers.connecting);
    actions.receiver_start.hidden = Boolean(receiver.active);
    actions.receiver_start.disabled = pending || !ready;
    actions.receiver_stop.hidden = !receiver.active;
    actions.receiver_stop.disabled = pending;
    actions.receiver_stop.dataset.session = receiver.session || "";
    actions.receiver_confirm.hidden = !receiver.approval;
    actions.receiver_confirm.disabled = pending;
    actions.receiver_confirm.dataset.session = receiver.approval || "";
    text(actions.receiver_confirm, receiver.detail === "Allow phone audio" ? "Allow phone audio" : "Confirm pairing");
    page.querySelector("[data-receiver-help]").hidden = !receiver.pairing;
    text(receiverStatus, ready
      ? [receiver.title, receiver.detail].filter(Boolean).join(" · ")
      : "Waiting for Chapter’s player…");

    actions.speaker_scan.disabled = pending || !ready || receiver.active || busy;
    actions.speaker_cancel.hidden = !busy || receiver.active;
    actions.speaker_cancel.disabled = pending;
    text(speakerStatus, receiver.active ? "Stop phone audio to change speakers." : speakers.message || "");
    renderSpeakerList(speakers.devices || [], pending || Boolean(receiver.active || speakers.connecting));
  }

  async function poll() {
    if (loading) return;
    loading = true;
    const checked = request;
    try {
      const response = await fetch("/settings/bluetooth/status?request=" + encodeURIComponent(checked), {
        headers: {"X-Requested-With": "fetch"}
      });
      if (!response.ok) throw Error(response.status === 401 ? "Sign in to manage Bluetooth." : "Bluetooth status unavailable.");
      current = await response.json();
      if (statusUnavailable && !request && !sending) showFeedback("");
      statusUnavailable = false;
      if (checked && checked === request) {
        if (current.outcome === "applied") {
          request = "";
          showFeedback("");
        } else if (current.outcome === "rejected" || Date.now() >= receiptDeadline) {
          request = "";
          showFeedback(current.outcome === "rejected"
            ? "Chapter could not apply that action. Check the current status and try again."
            : "Chapter has not responded yet. Check the player before trying again.");
        }
      }
    } catch (error) {
      current = {};
      statusUnavailable = true;
      if (checked && Date.now() >= receiptDeadline) request = "";
      showFeedback(error.message);
    } finally {
      loading = false;
      render();
    }
  }

  page.addEventListener("click", async event => {
    const button = event.target.closest("[data-bluetooth-action]");
    if (!button || button.disabled || sending || request) return;
    sending = true;
    showFeedback("Sending to Chapter…");
    render();
    try {
      const response = await fetch("/settings/bluetooth", {
        method: "POST",
        headers: {"X-Requested-With": "fetch"},
        body: new URLSearchParams({
          csrf_token: token,
          action: button.dataset.bluetoothAction,
          address: button.dataset.address || "",
          session: button.dataset.session || ""
        })
      });
      const result = await response.json();
      if (!response.ok) throw Error(result.error || "Bluetooth command failed.");
      request = result.id;
      receiptDeadline = Date.now() + 8000;
    } catch (error) {
      showFeedback(error.message);
    } finally {
      sending = false;
      render();
      poll();
    }
  });

  poll();
  window.setInterval(poll, 1000);
})();
