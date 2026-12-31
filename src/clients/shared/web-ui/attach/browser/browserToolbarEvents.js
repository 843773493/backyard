export function bindBrowserToolbarEvents({
  attachToggle,
  refreshStateButton,
  backButton,
  forwardButton,
  reloadButton,
  addressInput,
  urlForm,
  isAttached,
  attach,
  detach,
  loadSnapshot,
  command,
  navigate,
  updateControls,
  setStatus,
}) {
  attachToggle.addEventListener("click", () => {
    if (isAttached()) {
      detach();
    } else {
      attach();
    }
  });

  refreshStateButton.addEventListener("click", () => {
    void loadSnapshot().catch((error) => {
      setStatus(error instanceof Error ? error.message : String(error), true);
    });
  });

  backButton.addEventListener("click", () => command("back"));
  forwardButton.addEventListener("click", () => command("forward"));
  reloadButton.addEventListener("click", () => command("reload"));
  addressInput.addEventListener("input", updateControls);

  urlForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const targetUrl = addressInput.value.trim();
    if (!targetUrl) {
      setStatus("请输入要打开的 URL", true);
      return;
    }
    navigate(targetUrl);
  });
}
