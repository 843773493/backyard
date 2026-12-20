const stable = Object.freeze({
  id: "stable", name: "BoxTeam", npmPackage: "boxteam", runtimePrefix: "@boxteam/runtime",
  homeDirectory: ".boxteams", gatewayPort: 8014, backendPort: 8010,
  windowsToastActivator: "{70362CEE-AC29-4D34-B12C-F64C43EDF181}",
});
const insiders = Object.freeze({
  id: "insiders", name: "BoxTeam Insiders", npmPackage: "boxteam-insiders", runtimePrefix: "@boxteam/insiders-runtime",
  homeDirectory: ".boxteams-insiders", gatewayPort: 8114, backendPort: 8110,
  windowsToastActivator: "{FDF7A941-26D5-470B-9D39-B71F5CF03733}",
});

export function productEdition(id = "stable") {
  if (id === stable.id) return stable;
  if (id === insiders.id) return insiders;
  throw new Error(`未知 BoxTeam 发行类别：${String(id)}`);
}

/** @param {string} version */
export function desktopInstallerFilename(version, edition = stable) {
  return `${edition.npmPackage}-desktop-windows-x64-${version}-setup.exe`;
}
