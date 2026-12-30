import { routes } from "./httpRouteIndex.js";

/** 与 Gateway 共享挂载路由的静态索引，动态参数每次只消耗一个路径段。 */
export function lookupOperation(method, path) {
  let node = routes[method];
  for (const segment of path.split("?", 1)[0].replace(/^\/+|\/+$/g, "").split("/")) {
    if (!node) return undefined;
    const child = Object.hasOwn(node, segment) ? node[segment] : node["{}"];
    if (!child) return node["*"];
    node = child;
  }
  return node?.[""];
}
