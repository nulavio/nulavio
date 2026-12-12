/* Shared by the unlock page and the chooser, which can run before a browser window exists. */
const GUIDE = "https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection";

export function recoveryGuide(document, label, copied, failed) {
  const control = document.createElement("button");
  control.type = "button";
  control.textContent = label;
  const feedback = document.createElement("span");
  feedback.setAttribute("role", "status");
  control.addEventListener("click", async () => {
    try {
      await document.defaultView.navigator.clipboard.writeText(GUIDE);
      feedback.textContent = copied;
    } catch {
      feedback.textContent = failed;
    }
  });
  return [control, feedback];
}
