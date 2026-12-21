const stable = Object.freeze({
  id: "stable", name: "Backyard",
  cliName: "bkyd", npmPackage: "backyard-ai",
  artifactName: "backyard", runtimePrefix: "@backyard/runtime",
  homeDirectory: ".backyard", gatewayPort: 8014, backendPort: 8010,
  windowsToastActivator: "{70362CEE-AC29-4D34-B12C-F64C43EDF181}",
});
const insiders = Object.freeze({
  id: "insiders", name: "Backyard Insiders",
  cliName: "bkyd-insiders", npmPackage: "backyard-ai-insiders",
  artifactName: "backyard-insiders", runtimePrefix: "@backyard/insiders-runtime",
  homeDirectory: ".backyard-insiders", gatewayPort: 8114, backendPort: 8110,
  windowsToastActivator: "{FDF7A941-26D5-470B-9D39-B71F5CF03733}",
});

export function productEdition(id = "stable") {
  if (id === stable.id) return stable;
  if (id === insiders.id) return insiders;
  throw new Error(`未知 Backyard 发行类别：${String(id)}`);
}

/** @param {string} version */
export function desktopInstallerFilename(version, edition = stable) {
  return `${edition.artifactName}-desktop-windows-x64-${version}-setup.exe`;
}
