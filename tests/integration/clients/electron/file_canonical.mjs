import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { runFileCanonical } from '../../../support/workbench/scenarios/file_canonical.mjs';
import { launchElectron } from './launch.mjs';

await runFileCanonical({
  run: TestRunContext.fromTestFile('tests/integration/clients/electron/test_file_canonical.py'), launch: launchElectron,
});
