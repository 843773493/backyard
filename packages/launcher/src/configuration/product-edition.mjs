const stable = Object.freeze({
  id: "stable", name: "BoxTeam", npmPackage: "boxteam", runtimePrefix: "@boxteam/runtime",
  homeDirectory: ".boxteams", gatewayPort: 8014, backendPort: 8010,
});
const insiders = Object.freeze({
  id: "insiders", name: "BoxTeam Insiders", npmPackage: "boxteam-insiders", runtimePrefix: "@boxteam/insiders-runtime",
  homeDirectory: ".boxteams-insiders", gatewayPort: 8114, backendPort: 8110,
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
