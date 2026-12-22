import { fileURLToPath } from 'node:url';
import { build as esbuild, readProductIdentity } from '../../../src/clients/workbench/scripts/buildEnvironment.mjs';

const repository = fileURLToPath(new URL('../../../', import.meta.url));
const productDefine = JSON.stringify(readProductIdentity(repository));

/** 局部源码 bundle 使用本次工作树的产品元数据，输出仍由各用例管理。 */
export function build(options) {
  return esbuild({ ...options, define: { ...options.define, __BACKYARD_PRODUCT__: productDefine } });
}
