import { join } from "node:path";

export const brandingIcons = ["icon.png", "favicon.png", "icon.ico", "icon.icns"];

export function brandingDirectory(projectRoot, edition) {
  const root = join(projectRoot, "resources", "branding");
  return edition?.id === "insiders" ? join(root, "insiders") : root;
}
