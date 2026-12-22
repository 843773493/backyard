import { expect, test } from 'bun:test';
import { spawn, spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { chmodSync, cpSync, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import path from 'node:path';

const wine = Bun.which('wine');
const compiler32 = Bun.which('i686-w64-mingw32-gcc');
const nsis = process.env.BACKYARD_NSIS_BIN ?? Bun.which('makensis');
const runId = randomUUID();
const output = path.resolve('out/tests/packaging/installers/windows');

// Wine 中替换 Restart Manager 的占用观察，程序替换执行真实 NSIS。
const restartManager = String.raw`
#include <windows.h>
#include <wchar.h>
static BOOL programFiles;
__declspec(dllexport) DWORD WINAPI RmStartSession(DWORD *session, DWORD flags, WCHAR *key) {
  programFiles=FALSE;
  *session = 123; lstrcpyW(key,L"fixture"); return 0;
}
__declspec(dllexport) DWORD WINAPI RmRegisterResources(DWORD session, UINT count, LPCWSTR *files, UINT apps, void *processes, UINT services, LPCWSTR *names) {
  if (session != 123 || count != 1 || !files || !files[0] || !files[0][0]) return 87;
  if (lstrcmpiW(wcsrchr(files[0], L'\\') + 1,L"node.exe") == 0) programFiles=TRUE;
  return 0;
}
__declspec(dllexport) DWORD WINAPI RmEndSession(DWORD session) { return session == 123 ? 0 : 87; }
__declspec(dllexport) DWORD WINAPI RmGetList(DWORD session, UINT *needed, UINT *count, void *processes, DWORD *reasons) {
  if (session != 123 || *count != 0 || processes != NULL) return 87;
  if (GetEnvironmentVariableW(L"BACKYARD_TEST_RM_FAILURE",NULL,0)) return 5;
  if (programFiles && GetEnvironmentVariableW(L"BACKYARD_TEST_RESIDUAL_RUNTIME",NULL,0)) {
    *needed=5; return ERROR_MORE_DATA;
  }
  if (programFiles && GetEnvironmentVariableW(L"BACKYARD_TEST_TRANSIENT_RUNTIME",NULL,0)) {
    SetEnvironmentVariableW(L"BACKYARD_TEST_TRANSIENT_RUNTIME",NULL);
    *needed=1; return ERROR_MORE_DATA;
  }
  WCHAR desktop[MAX_PATH];
  if (GetEnvironmentVariableW(L"BACKYARD_TEST_DESKTOP",desktop,MAX_PATH) &&
      GetFileAttributesW(desktop) != INVALID_FILE_ATTRIBUTES) { *needed=1; return ERROR_MORE_DATA; }
  *needed=0; *count=0; *reasons=0; return 0;
}
`;
const executable = String.raw`
#define COBJMACROS
#include <windows.h>
#include <shlobj.h>
#include <stdio.h>
#include <wchar.h>

static int shortcut_arguments(const wchar_t *kind) {
  BOOL desktop=wcscmp(kind,L"desktop") == 0;
  WCHAR path[MAX_PATH], args[256];
  if (FAILED(SHGetFolderPathW(NULL,desktop ? CSIDL_DESKTOPDIRECTORY : CSIDL_PROGRAMS,
                              NULL,SHGFP_TYPE_CURRENT,path))) return 20;
  wcscat(path,L"\\Backyard.lnk");
  if (FAILED(CoInitialize(NULL))) return 21;
  IShellLinkW *link=NULL;
  IPersistFile *file=NULL;
  HRESULT result=CoCreateInstance(&CLSID_ShellLink,NULL,CLSCTX_INPROC_SERVER,&IID_IShellLinkW,(void **)&link);
  if (SUCCEEDED(result)) result=IShellLinkW_QueryInterface(link,&IID_IPersistFile,(void **)&file);
  if (SUCCEEDED(result)) result=IPersistFile_Load(file,path,STGM_READ);
  if (SUCCEEDED(result)) result=IShellLinkW_GetArguments(link,args,256);
  if (SUCCEEDED(result)) wprintf(L"%ls",args);
  if (file) IPersistFile_Release(file);
  if (link) IShellLinkW_Release(link);
  CoUninitialize();
  return FAILED(result) ? 22 : 0;
}

static int close_desktop(void) {
  WCHAR desktop[MAX_PATH];
  if (GetEnvironmentVariableW(L"BACKYARD_TEST_DESKTOP_REJECT",NULL,0)) return 21;
  if (GetEnvironmentVariableW(L"BACKYARD_TEST_DESKTOP_STUCK",NULL,0)) return 23;
  return GetEnvironmentVariableW(L"BACKYARD_TEST_DESKTOP",desktop,MAX_PATH) && DeleteFileW(desktop) ? 0 : 9;
}

int wmain(int argc, wchar_t **argv) {
  if (argc == 5 && wcscmp(argv[1],L"--silent-install") == 0) {
    // NSIS 要求最后的 /D 路径原样传入，包括路径中的空格。
    WCHAR command[MAX_PATH * 4];
    swprintf(command, MAX_PATH * 4, L"\"%ls\" /S /BACKYARD_HOME=\"%ls\" /D=%ls", argv[2], argv[4], argv[3]);
    STARTUPINFOW startup = { .cb = sizeof(startup) };
    PROCESS_INFORMATION process;
    if (!CreateProcessW(argv[2],command,NULL,NULL,FALSE,0,NULL,NULL,&startup,&process)) return 24;
    CloseHandle(process.hThread);
    DWORD result = 25;
    if (WaitForSingleObject(process.hProcess,INFINITE) == WAIT_OBJECT_0) GetExitCodeProcess(process.hProcess,&result);
    CloseHandle(process.hProcess);
    return result;
  }
  if (argc == 2 && wcscmp(argv[1],L"--profile") == 0) {
    WCHAR profile[MAX_PATH];
    if (FAILED(SHGetFolderPathW(NULL,CSIDL_PROFILE,NULL,SHGFP_TYPE_CURRENT,profile))) return 23;
    wprintf(L"%ls",profile); return 0;
  }
  if (argc == 4 && wcscmp(argv[1],L"--installer-launch") == 0 &&
      wcscmp(argv[3],L"--installed-tray --show-client") == 0) {
    WCHAR launch[MAX_PATH];
    if (GetEnvironmentVariableW(L"BACKYARD_TEST_RESTARTED",launch,MAX_PATH)) {
      HANDLE marker=CreateFileW(launch,GENERIC_WRITE,0,NULL,CREATE_NEW,FILE_ATTRIBUTE_NORMAL,NULL);
      if (marker==INVALID_HANDLE_VALUE) return 79;
      CloseHandle(marker);
    }
    return 0;
  }
  if (argc == 7 && wcscmp(argv[2],L"--worker") == 0) {
    if (GetFileAttributesW(argv[1]) == INVALID_FILE_ATTRIBUTES) return 74;
    if (wcscmp(argv[3],L"accept") == 0) return 0;
    if (wcscmp(argv[3],L"close-desktop") == 0 || wcscmp(argv[3],L"close-trial") == 0) return close_desktop();
    if (wcscmp(argv[3],L"before-trial") == 0) {
      return GetEnvironmentVariableW(L"BACKYARD_TEST_DURABLE_UPGRADE",NULL,0) ? 10 : 0;
    }
    if (wcscmp(argv[3],L"ready") == 0) {
      WCHAR desktop[MAX_PATH];
      if (GetEnvironmentVariableW(L"BACKYARD_TEST_DESKTOP",desktop,MAX_PATH)) {
        HANDLE marker=CreateFileW(desktop,GENERIC_WRITE,0,NULL,CREATE_NEW,FILE_ATTRIBUTE_NORMAL,NULL);
        if (marker==INVALID_HANDLE_VALUE) return 78;
        CloseHandle(marker);
      }
      return GetEnvironmentVariableW(L"BACKYARD_TEST_UPDATE_READY",NULL,0) ? 0 : 75;
    }
    BOOL commit=wcscmp(argv[3],L"commit") == 0;
    if (commit || wcscmp(argv[3],L"rollback") == 0) {
      WCHAR active[MAX_PATH], settled[MAX_PATH];
      swprintf(active,MAX_PATH,L"%ls\\.backyard-updates\\active.json",argv[4]);
      swprintf(settled,MAX_PATH,L"%ls\\%ls",argv[5],commit ? L"committed" : L"finished");
      return MoveFileW(active,settled) ? 0 : 76;
    }
    return 77;
  }
  if (argc == 3 && wcscmp(argv[1],L"--shortcut-arguments") == 0) return shortcut_arguments(argv[2]);
  if ((argc == 2 || argc == 3) && wcscmp(argv[1],L"--version-from-registry") == 0) {
    wchar_t value[128]=L""; DWORD size=sizeof(value);
    wchar_t key[256];
    swprintf(key,256,L"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\%ls",argc == 3 ? argv[2] : L"Backyard");
    LSTATUS result=RegGetValueW(HKEY_CURRENT_USER,key,L"DisplayVersion",RRF_RT_REG_SZ|RRF_SUBKEY_WOW6464KEY,NULL,value,&size);
    if(result == ERROR_SUCCESS) wprintf(L"%ls",value); return 0;
  }
  if (argc == 5 && wcscmp(argv[1],L"--lock") == 0) {
    HANDLE lock=CreateFileW(argv[2],FILE_LIST_DIRECTORY,FILE_SHARE_READ|FILE_SHARE_WRITE,NULL,OPEN_EXISTING,FILE_FLAG_BACKUP_SEMANTICS,NULL);
    if(lock==INVALID_HANDLE_VALUE)return 17;
    HANDLE ready=CreateFileW(argv[3],GENERIC_WRITE,FILE_SHARE_READ,NULL,CREATE_ALWAYS,FILE_ATTRIBUTE_NORMAL,NULL); CloseHandle(ready);
    for(int n=0;n<600 && GetFileAttributesW(argv[4])==INVALID_FILE_ATTRIBUTES;n++)Sleep(50);
    CloseHandle(lock);return 0;
  }
  if (argc == 4 && wcscmp(argv[3],L"--close-desktop") == 0) return close_desktop();
  if (argc == 5 && wcscmp(argv[3],L"--preview-upgrade") == 0) {
    WCHAR failure[16];
    if (GetEnvironmentVariableW(L"BACKYARD_TEST_UPGRADE_PREFLIGHT_FAILURE",failure,16)) {
      fputs("source_fanout workspace:user_local:5:fixture (applying)",stderr);
      return 1;
    }
    return 0;
  }
  if (argc == 5 && wcscmp(argv[3],L"--stop-when-idle") == 0 && GetEnvironmentVariableW(L"BACKYARD_TEST_UPDATE_BUSY",NULL,0)) return 25;
  wchar_t failure[16];
  if (GetEnvironmentVariableW(L"BACKYARD_TEST_STOP_FAILURE",failure,16)) return 7;
  return 0;
}
`;

function windowsPath(file) { return 'Z:' + file.replaceAll('/', '\\'); }

// 真实系统 API 的退出行为另需 Windows 实机验收；不把 Wine 替身当成该证据。
test.skipIf(process.platform !== 'linux' || !wine || !compiler32 || !nsis)(
  '真实 NSIS 复用组件、修复同版本安装并按数据兼容性处理失败', async () => {
    const workspace = path.join(output, 'workspace', runId);
    const artifacts = path.join(output, 'artifacts', runId);
    const winePrefix = path.join(workspace, 'wine');
    const driveC = path.join(winePrefix, 'drive_c');
    const customDrive = path.join(workspace, 'drive_q');
    const fixture = path.join(driveC, 'backyard-fixture');
    const installed = path.join(customDrive, 'Backyard 程序');
    const home = path.join(fixture, '独立 Home');
    const installPath = file => (file.startsWith(customDrive + path.sep)
      ? 'Q:\\' + path.relative(customDrive, file)
      : 'C:\\' + path.relative(driveC, file)).replaceAll('/', '\\');
    const customInstallPath = installPath(installed);
    const environment = { ...process.env, WINEPREFIX: winePrefix, WINEARCH: 'win64', WINEDEBUG: '-all',
      WINEDLLOVERRIDES: 'rstrtmgr=n;mscoree,mshtml=', BACKYARD_HOME: installPath(home),
      BACKYARD_TEST_INSTALL_WRITE_FAILURE: '0' };
    for (const directory of [workspace, artifacts]) mkdirSync(directory, { recursive: true });
    let sequence = 0;
    function run(command, args, env = environment, timeout = 20_000) {
      const result = spawnSync(command, args, { cwd: workspace, env, encoding: 'utf8', timeout });
      const prefix = path.join(artifacts, String(sequence++));
      writeFileSync(prefix + '.stdout.raw', result.stdout ?? '');
      writeFileSync(prefix + '.stderr.raw', result.stderr ?? '');
      writeFileSync(prefix + '.result.json', JSON.stringify({ command: [command, ...args], cwd: workspace,
        status: result.status, signal: result.signal, error: result.error?.message }));
      const profiles = path.join(environment.WINEPREFIX, 'drive_c/users');
      if (command === wine && existsSync(profiles)) for (const user of readdirSync(profiles)) {
        const log = path.join(profiles, user, 'Temp/Backyard-install.log');
        if (existsSync(log)) writeFileSync(prefix + '.install.log', readFileSync(log).toString('utf16le'));
      }
      expect(result.error).toBeUndefined();
      expect(result.signal).toBeNull();
      return result;
    }
    const source = path.join(workspace, 'executable.c');
    const binary = path.join(workspace, 'fixture.exe');
    writeFileSync(source, executable);
    expect(run(compiler32, ['-municode', '-O2', source, '-o', binary, '-ladvapi32', '-lshell32', '-lole32', '-luuid']).status).toBe(0);
    writeFileSync(path.join(workspace, 'restart-manager.c'), restartManager);
    expect(run(compiler32, ['-shared', '-Wl,--kill-at', path.join(workspace, 'restart-manager.c'), '-o', path.join(workspace, 'rstrtmgr.dll')]).status).toBe(0);
    const templates = path.join(workspace, 'packaging/installers');
    mkdirSync(templates, { recursive: true });
    const template = path.join(templates, 'windows.nsi');
    const installerSource = readFileSync('packaging/installers/windows.nsi', 'utf8');
    const writeUninstaller = '  WriteUninstaller "$INSTDIR\\Uninstall.exe"';
    const successDialog = 'MessageBox MB_ICONINFORMATION|MB_OK "已更新到 Backyard ${VERSION}。"';
    const tokenInformation = "System::Call 'advapi32::GetTokenInformation(p r1, i 18, *i .r0, i 4, *i .r3) i .r2'";
    const folderDialog = '  nsDialogs::SelectFolderDialog "${PROMPT}" "$1"\n';
    const validateSilent = '  ${If} ${Silent}\n';
    // 在程序已经切换后模拟维护入口写入失败，只替换测试模板中的 I/O 边界。
    expect(installerSource).toContain(writeUninstaller);
    expect(installerSource).toContain(successDialog);
    expect(installerSource).toContain(tokenInformation);
    expect(installerSource).toContain(folderDialog);
    expect(installerSource).toContain(validateSilent);
    // Wine 报告 Full，替换该 API 的回值以模拟 Windows 的当前用户和显式提权入口。
    writeFileSync(template, installerSource.replace(tokenInformation, [
      'ReadEnvStr $0 "BACKYARD_TEST_ELEVATION_TYPE"',
      '${If} $0 == ""',
      '  StrCpy $0 3',
      '${EndIf}',
      'StrCpy $2 1',
    ].join('\n  ')).replace(folderDialog, '').replace(validateSilent, [
      validateSilent.trimEnd(),
      '    ReadEnvStr $0 "BACKYARD_TEST_PROGRAM_PICK"',
      '    ${If} $0 != ""',
      // 静默 Wine 只替代文件夹对话框的返回值，仍走正式按钮回调和路径校验。
      '      Push $0',
      '      Push 0',
      '      Call PickProgramLocation',
      '      ReadEnvStr $0 "BACKYARD_TEST_HOME_PICK"',
      '      Push $0',
      '      Push 0',
      '      ReadEnvStr $0 "BACKYARD_TEST_REUSE_HOME"',
      '      ${If} $0 == "1"',
      '        Call PickExistingHomeLocation',
      '      ${Else}',
      '        Call PickHomeLocation',
      '      ${EndIf}',
      '    ${EndIf}',
      '',
    ].join('\n')).replace(writeUninstaller, [
      '  ReadEnvStr $0 "BACKYARD_TEST_INSTALL_WRITE_FAILURE"',
      '  ${If} $0 == "1"',
      '    SetErrors',
      '  ${Else}',
      '  ' + writeUninstaller,
      '  ${EndIf}',
    ].join('\n')).replace(
      'MessageBox MB_ICONSTOP|MB_OK "${MESSAGE}$\\r$\\n安装日志：$TEMP\\${PRODUCT_NAME}-install.log"\n',
      match => match.trimEnd() + ' /SD IDOK\n',
    ).replace(
      'MessageBox MB_ICONSTOP|MB_OK "$UpdateFailure$\\r$\\n安装日志：$TEMP\\${PRODUCT_NAME}-install.log"',
      '$& /SD IDOK', // 仅关闭 Wine 静默验收的错误弹窗。
    ).replace(
      successDialog,
      'Push "测试：请求显示在线更新成功弹窗"\n    Call LogMessage',
    ));
    writeFileSync(path.join(templates, 'windows-lifecycle.mjs'), readFileSync('packaging/installers/windows-lifecycle.mjs'));
    // 明确替换 OS DLL 边界，不改变安装事务的任何指令或条件。
    writeFileSync(path.join(templates, 'windows-processes.nsh'), readFileSync('packaging/installers/windows-processes.nsh', 'utf8')
      .replaceAll('rstrtmgr::', windowsPath(path.join(workspace, 'rstrtmgr.dll')) + '::'));
    const builder = path.join(artifacts, 'compile.mjs');
    writeFileSync(builder, `import { compileWindowsInstaller } from ${JSON.stringify(new URL('./windows-package.mjs', import.meta.url).href)};
import { productEdition } from ${JSON.stringify(new URL('../../packages/launcher/src/configuration/product-edition.mjs', import.meta.url).href)};
const [packageRoot, output, version, mode, edition] = process.argv.slice(2);
await compileWindowsInstaller({ projectRoot: process.cwd(), packageRoot, output, version, online: mode === 'online', edition: productEdition(edition) });
`);
    function build(version, mode = 'offline', edition = 'stable') {
      const payload = path.join(workspace, 'payload-' + version);
      const sourceVersion = mode === 'node-and-desktop-app' ? '1.2.5' : version;
      const files = { 'runtime/version.txt': sourceVersion, 'launcher/version.txt': sourceVersion, 'runtime/runtime-manifest.json': '{}',
        'runtime/application/resources/branding/icon.ico': readFileSync('resources/branding/icon.ico'),
        'launcher/windows-apply-update.mjs': '// 在线 worker 进程边界由 Windows fixture 接管。',
        'Backyard.exe': readFileSync(binary), 'BackyardDoctor.exe': readFileSync(binary),
        'runtime/desktop/backyard.exe': readFileSync(binary), 'runtime/node/node.exe': readFileSync(binary),
        'runtime/desktop/resources/app.asar': version, 'runtime/desktop/resources/runtime.pak': '同一 Electron 资源',
        'runtime/python/python.exe': '同一解释器', 'runtime/python/Lib/site-packages/dependency/source.py': '同一依赖',
        'runtime/application/backyard_plugin_sdk/source.py': sourceVersion,
        'runtime/chromium/Bin/chrome.exe': '同一浏览器' };
      if (version === '1.2.3') files['runtime/obsolete.txt'] = '旧版已删除的程序文件';
      if (mode === 'node-and-desktop-app') {
        files['runtime/node/node.exe'] = Buffer.concat([Buffer.from(files['runtime/node/node.exe']), Buffer.from(version)]);
      } else if (mode === 'online') {
        // 这一案例更换所有组件，停旧后的数据判断由上面的 worker 替身提供。
        for (const file of ['runtime/desktop/backyard.exe', 'runtime/node/node.exe', 'runtime/python/python.exe',
          'runtime/python/Lib/site-packages/dependency/source.py', 'runtime/chromium/Bin/chrome.exe']) {
          files[file] = Buffer.concat([Buffer.from(files[file]), Buffer.from(version)]);
        }
      }
      for (const [name, body] of Object.entries(files)) {
        const file = path.join(payload, name); mkdirSync(path.dirname(file), { recursive: true }); writeFileSync(file, body);
      }
      const setup = path.join(workspace, `setup-${version}.exe`);
      const result = run(process.execPath, [builder, payload, setup, version, mode === 'offline' ? 'offline' : 'online', edition],
        { ...environment, BACKYARD_NSIS_BIN: nsis });
      if (result.status !== 0) throw new Error(result.stderr);
      return setup;
    }
    const first = build('1.2.3');
    const second = build('1.2.4');
    const third = build('1.2.5');
    try {
    const version = (name = 'Backyard') => run(wine, [binary, '--version-from-registry', name]).stdout.trim();
    async function uninstall(directory, name) {
      expect(run(wine, [path.join(directory, 'Uninstall.exe'), '/S']).status).toBe(0);
      const deadline = performance.now() + 10_000;
      // NSIS 从临时副本异步卸载；等待实际卸载提交。
      while (version(name) !== '' && performance.now() < deadline) await Bun.sleep(50);
      expect(version(name)).toBe('');
      expect(existsSync(path.join(directory, 'runtime'))).toBe(false);
      expect(existsSync(path.join(directory, 'launcher'))).toBe(false);
    }
    const profile = run(wine, [binary, '--profile'], environment, 120_000);
    expect(profile.status).toBe(0);
    mkdirSync(customDrive);
    symlinkSync(customDrive, path.join(winePrefix, 'dosdevices/q:'), 'dir');
    const userProfile = profile.stdout.trim();
    expect(userProfile).toMatch(/^C:\\users\\[^\\]+$/i);
    const profileRoot = path.join(driveC, ...userProfile.slice(3).split('\\'));
    const defaultInstallation = path.join(profileRoot, 'AppData/Local/Programs/Backyard');
    const elevatedLog = path.join(artifacts, `${sequence}.install.log`);
    expect(run(wine, [first, '/S'], { ...environment, BACKYARD_TEST_ELEVATION_TYPE: '2' }).status).not.toBe(0);
    expect(readFileSync(elevatedLog, 'utf8')).toContain('勿选择以管理员身份运行');
    expect(existsSync(defaultInstallation)).toBe(false);
    expect(run(wine, [first, '/S'], environment, 90_000).status).toBe(0);
    expect(readFileSync(path.join(defaultInstallation, 'runtime/.backyard-install-home'), 'utf16le'))
      .toBe(`${userProfile}\\.backyard`);
    const insiders = build('1.2.6', 'offline', 'insiders');
    const insidersInstallation = path.join(profileRoot, 'AppData/Local/Programs/Backyard Insiders');
    expect(run(wine, [insiders, '/S'], environment, 90_000).status).toBe(0);
    expect(readFileSync(path.join(insidersInstallation, 'runtime/.backyard-install-home'), 'utf16le'))
      .toBe(`${userProfile}\\.backyard-insiders`);
    expect(version('Backyard Insiders')).toBe('1.2.6');
    expect(version()).toBe('1.2.3');
    expect(readdirSync(profileRoot, { recursive: true })).toContain(path.join('Desktop', 'Backyard Insiders.lnk'));
    await uninstall(insidersInstallation, 'Backyard Insiders');
    expect(version()).toBe('1.2.3');
    expect(existsSync(path.join(profileRoot, 'Desktop', 'Backyard.lnk'))).toBe(true);
    await uninstall(defaultInstallation);
    const chosenParent = path.join(customDrive, '安装区');
    const existingHome = path.join(chosenParent, '以前的 Home');
    const existingInsidersHome = path.join(chosenParent, '.BACKYARD-INSIDERS');
    const existingProgramFolder = path.join(customDrive, '重新安装', 'backyard');
    for (const directory of [existingHome, existingInsidersHome, existingProgramFolder]) mkdirSync(directory, { recursive: true });
    writeFileSync(path.join(existingHome, 'keep.txt'), '用户原数据');
    for (const [setup, name, programPick, homePick, programDir, dataDir, reuseHome] of [
      [first, 'Backyard', installPath(chosenParent), installPath(chosenParent),
        path.join(chosenParent, 'Backyard'), path.join(chosenParent, '.backyard'), false],
      [insiders, 'Backyard Insiders', 'Q:\\', installPath(existingInsidersHome),
        path.join(customDrive, 'Backyard Insiders'), existingInsidersHome, false],
      [first, 'Backyard', installPath(existingProgramFolder), installPath(existingHome),
        existingProgramFolder, existingHome, true],
    ]) {
      expect(run(wine, [setup, '/S'], { ...environment, BACKYARD_TEST_PROGRAM_PICK: programPick,
        BACKYARD_TEST_HOME_PICK: homePick, BACKYARD_TEST_REUSE_HOME: Number(reuseHome).toString() }, 90_000).status).toBe(0);
      expect(readFileSync(path.join(programDir, 'runtime/.backyard-install-home'), 'utf16le')).toBe(installPath(dataDir));
      await uninstall(programDir, name);
    }
    expect(readFileSync(path.join(existingHome, 'keep.txt'), 'utf8')).toBe('用户原数据');
    for (const protectedDirectory of ['Program Files', 'Program Files (x86)', 'windows']) {
      const forbidden = path.join(driveC, protectedDirectory, 'Backyard');
      const directoryLog = path.join(artifacts, `${sequence}.install.log`);
      expect(run(wine, [binary, '--silent-install', windowsPath(first), installPath(forbidden), environment.BACKYARD_HOME])
        .status).not.toBe(0);
      expect(readFileSync(directoryLog, 'utf8')).toContain('系统盘只允许安装到当前用户目录');
      expect(existsSync(forbidden)).toBe(false);
    }
    const legacyKey = 'HKLM\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Backyard';
    expect(run(wine, ['reg.exe', 'add', legacyKey, '/v', 'InstallLocation', '/d', customInstallPath, '/f', '/reg:64']).status).toBe(0);
    const legacyInstallLog = path.join(artifacts, `${sequence}.install.log`);
    expect(run(wine, [first, '/S']).status).not.toBe(0);
    expect(readFileSync(legacyInstallLog, 'utf8')).toContain('检测到旧的系统级安装');
    expect(existsSync(installed)).toBe(false);
    expect(version()).toBe('');
    expect(run(wine, ['reg.exe', 'delete', legacyKey, '/f', '/reg:64']).status).toBe(0);
    const unregistered = path.join(customDrive, 'unknown-installation');
    mkdirSync(path.join(unregistered, 'runtime'), { recursive: true });
    writeFileSync(path.join(unregistered, 'runtime/keep.txt'), '未登记文件');
    expect(run(wine, [first, '/S', '/D=' + installPath(unregistered)], environment, 90_000).status).not.toBe(0);
    expect(readFileSync(path.join(unregistered, 'runtime/keep.txt'), 'utf8')).toBe('未登记文件');
    const readOnly = path.join(customDrive, 'read-only');
    mkdirSync(readOnly);
    chmodSync(readOnly, 0o555);
    try {
      const failedDirectoryLog = path.join(artifacts, `${sequence}.install.log`);
      expect(run(wine, [first, '/S', '/D=' + installPath(readOnly)]).status).not.toBe(0);
      expect(readFileSync(failedDirectoryLog, 'utf8')).toMatch(/当前用户无法在此目录(?:创建|重命名|删除)文件/);
      expect(readdirSync(readOnly)).toEqual([]);
    } finally {
      chmodSync(readOnly, 0o755);
    }
    expect(version()).toBe('');
    const initial = run(wine, [binary, '--silent-install', windowsPath(first), customInstallPath, environment.BACKYARD_HOME], environment, 90_000);
    expect(initial.status).toBe(0);
    expect(readFileSync(path.join(installed, 'runtime/.backyard-install-home'), 'utf16le')).toBe(environment.BACKYARD_HOME);
    for (const shortcut of ['desktop', 'start-menu']) {
      const args = run(wine, [binary, '--shortcut-arguments', shortcut]);
      expect(args.status).toBe(0);
      expect(args.stdout.trim()).toBe('--installed-tray --show-client');
    }
    const userFile = path.join(installed, 'user-content/notes.txt');
    for (const file of [path.join(home, 'credentials.txt'), userFile, path.join(workspace, 'project/.bkyd/sessions/keep.json')]) {
      mkdirSync(path.dirname(file), { recursive: true }); writeFileSync(file, '用户数据原字节');
    }
    expect(version()).toBe('1.2.3');
    unlinkSync(path.join(installed, 'runtime/.backyard-components.ini'));
    expect(run(wine, [second, '/S']).status).toBe(0);
    expect(version()).toBe('1.2.4');
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.4');
    expect(existsSync(path.join(installed, 'runtime/obsolete.txt'))).toBe(false);
    expect(existsSync(path.join(installed, '.backyard-previous'))).toBe(false);
    writeFileSync(path.join(installed, 'runtime/version.txt'), '需同版本修复');
    expect(run(wine, [second, '/S']).status).toBe(0);
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.4');
    expect(run(wine, [first, '/S']).status).not.toBe(0);
    expect(version()).toBe('1.2.4');
    const blockedPreviewLog = path.join(artifacts, `${sequence}.install.log`);
    const runningDesktop = path.join(workspace, 'desktop-during-preflight');
    writeFileSync(runningDesktop, '');
    expect(run(wine, [third, '/S'], { ...environment, BACKYARD_TEST_DESKTOP: windowsPath(runningDesktop),
      BACKYARD_TEST_UPGRADE_PREFLIGHT_FAILURE: '1' }).status).not.toBe(0);
    expect(existsSync(runningDesktop)).toBe(true);
    expect(readFileSync(blockedPreviewLog, 'utf8')).toContain('source_fanout workspace:user_local:5:fixture (applying)');
    expect(version()).toBe('1.2.4');
    expect(existsSync(path.join(installed, '.backyard-incoming'))).toBe(false);
    for (const variable of ['BACKYARD_TEST_STOP_FAILURE', 'BACKYARD_TEST_RM_FAILURE']) {
      expect(run(wine, [third, '/S'], { ...environment, [variable]: '1' }).status).not.toBe(0);
      expect(version()).toBe('1.2.4');
      expect(readFileSync(path.join(installed, 'launcher/version.txt'), 'utf8')).toBe('1.2.4');
      expect(existsSync(path.join(installed, '.backyard-incoming'))).toBe(false);
    }
    const residualLog = path.join(artifacts, `${sequence}.install.log`);
    expect(run(wine, [third, '/S'], { ...environment, BACKYARD_TEST_RESIDUAL_RUNTIME: '1' }).status).not.toBe(0);
    expect(readFileSync(residualLog, 'utf8')).toContain('仍有 5 个进程使用此 Backyard 安装目录。若 Backyard 已关闭，请启动原版本');
    expect(version()).toBe('1.2.4');
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.4');
    expect(existsSync(path.join(installed, '.backyard-incoming'))).toBe(false);
    const desktop = path.join(workspace, 'desktop-running');
    writeFileSync(desktop, '');
    const withDesktop = { ...environment, BACKYARD_TEST_DESKTOP: windowsPath(desktop) };
    const rejectedDesktopLog = path.join(artifacts, `${sequence}.install.log`);
    expect(run(wine, [third, '/S'], { ...withDesktop, BACKYARD_TEST_DESKTOP_REJECT: '1' }).status).not.toBe(0);
    expect(readFileSync(rejectedDesktopLog, 'utf8')).toContain('工作台没有同意关闭');
    expect(version()).toBe('1.2.4');
    expect(existsSync(desktop)).toBe(true);
    expect(existsSync(path.join(installed, '.backyard-incoming'))).toBe(false);
    const ready = path.join(workspace, 'lock-ready');
    const release = path.join(workspace, 'release-lock');
    const locker = spawn(wine, [binary, '--lock', installPath(path.join(installed, 'runtime')), windowsPath(ready), windowsPath(release)], { env: environment, stdio: 'ignore' });
    try {
      const deadline = performance.now() + 10_000;
      while (!existsSync(ready) && performance.now() < deadline) await Bun.sleep(50);
      expect(existsSync(ready)).toBe(true);
      expect(run(wine, [third, '/S']).status).not.toBe(0);
      expect(version()).toBe('1.2.4');
      expect(readFileSync(path.join(installed, 'launcher/version.txt'), 'utf8')).toBe('1.2.4');
      expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.4');
    } finally {
      writeFileSync(release, 'release');
      if (locker.exitCode === null && locker.signalCode === null) await new Promise(resolve => locker.once('exit', resolve));
    }
    const reused = ['runtime/node/node.exe', 'runtime/python/python.exe', 'runtime/python/Lib/site-packages/dependency/source.py',
      'runtime/desktop/backyard.exe', 'runtime/desktop/resources/runtime.pak'];
    const fileId = file => statSync(path.join(installed, file), { bigint: true }).ino;
    const previousIds = reused.map(fileId);
    expect(run(wine, [third, '/S'], { ...environment, BACKYARD_TEST_INSTALL_WRITE_FAILURE: '1' }).status).not.toBe(0);
    expect(version()).toBe('1.2.4');
    expect(reused.map(fileId)).toEqual(previousIds);
    const sdk = path.join(installed, 'runtime/application/backyard_plugin_sdk/source.py');
    expect(readFileSync(sdk, 'utf8')).toBe('1.2.4');
    expect(existsSync(path.join(installed, '.backyard-previous'))).toBe(false);
    expect(existsSync(path.join(installed, '.backyard-incoming'))).toBe(false);
    rmSync(path.join(installed, 'runtime/chromium'), { recursive: true });
    expect(run(wine, [third, '/S'], { ...withDesktop, BACKYARD_TEST_TRANSIENT_RUNTIME: '1' }).status).toBe(0);
    expect(existsSync(desktop)).toBe(false);
    expect(version()).toBe('1.2.5');
    expect(reused.map(fileId)).toEqual(previousIds);
    expect(readFileSync(sdk, 'utf8')).toBe('1.2.5');
    expect(readFileSync(path.join(installed, 'runtime/chromium/Bin/chrome.exe'), 'utf8')).toBe('同一浏览器');
    await uninstall(installed);
    for (const file of [path.join(home, 'credentials.txt'), userFile, path.join(workspace, 'project/.bkyd/sessions/keep.json')]) {
      expect(readFileSync(file, 'utf8')).toBe('用户数据原字节');
    }
    expect(run(wine, [binary, '--silent-install', windowsPath(third), customInstallPath, environment.BACKYARD_HOME], environment, 90_000).status).toBe(0);
    const onlineVersion = '1.2.8';
    const online = build(onlineVersion, 'online');
    const updates = path.join(installed, '.backyard-updates');
    const active = path.join(updates, 'active.json');
    const backup = path.join(installed, '.backyard-previous', 'runtime/version.txt');
    function prepareOnline(version, entries, whenIdle = false) {
      const generation = readFileSync(path.join(installed, 'runtime/.backyard-components.ini'), 'utf8')
        .match(/^generation=(.+)$/m)?.[1]?.trim();
      expect(generation).toBeTruthy();
      const id = randomUUID();
      const attempt = path.join(updates, id);
      mkdirSync(attempt, { recursive: true });
      const candidate = path.join(workspace, 'payload-' + version);
      const staged = path.join(attempt, 'payload');
      if (entries) {
        for (const entry of entries) {
          mkdirSync(path.dirname(path.join(staged, entry)), { recursive: true });
          cpSync(path.join(candidate, entry), path.join(staged, entry), { recursive: true });
        }
      } else {
        cpSync(candidate, staged, { recursive: true });
      }
      cpSync(binary, path.join(attempt, 'node.exe'));
      writeFileSync(path.join(attempt, 'transaction.ini'),
        Buffer.from(`\uFEFF[transaction]\r\nid=${id}\r\nfrom=${generation}\r\nto=${version}\r\nhome=${environment.BACKYARD_HOME}\r\ninstaller_pid=0\r\nwhen_idle=${Number(whenIdle)}\r\n`, 'utf16le'));
      writeFileSync(active, JSON.stringify({ id }));
      return { id, attempt };
    }
    const sparseVersion = '1.2.7';
    const sparse = build(sparseVersion, 'node-and-desktop-app');
    const desktopApp = 'runtime/desktop/resources/app.asar';
    const entries = ['runtime/node', desktopApp];
    const sparseAttempt = prepareOnline(sparseVersion, entries);
    const beforeUpdate = ['Backyard.exe', 'runtime/runtime-manifest.json', 'runtime/chromium/Bin/chrome.exe', desktopApp, ...reused];
    const originalIds = new Map(beforeUpdate.map(file => [file, fileId(file)]));
    expect(run(wine, [sparse, '/S', '/BACKYARD_UPDATE=' + sparseAttempt.id], environment, 60_000).status).not.toBe(0);
    expect(existsSync(path.join(sparseAttempt.attempt, 'finished'))).toBe(true);
    expect(beforeUpdate.map(fileId)).toEqual([...originalIds.values()]);
    expect(existsSync(backup)).toBe(false);

    const restarted = path.join(workspace, 'old-desktop-restarted');
    for (const [condition, reason] of [
      ['BACKYARD_TEST_DESKTOP_REJECT', '工作台没有同意关闭'],
      ['BACKYARD_TEST_DESKTOP_STUCK', '桌面已确认接收退出请求，但仍未关闭'],
    ]) {
      const blocked = prepareOnline(sparseVersion, entries);
      const blockedLog = path.join(artifacts, `${sequence}.install.log`);
      writeFileSync(desktop, '');
      expect(run(wine, [sparse, '/S', '/BACKYARD_UPDATE=' + blocked.id],
        { ...withDesktop, [condition]: '1', BACKYARD_TEST_RESTARTED: windowsPath(restarted) }, 60_000).status).not.toBe(0);
      expect(readFileSync(blockedLog, 'utf8')).toContain(reason);
      expect(readFileSync(path.join(blocked.attempt, 'error.txt'), 'utf16le')).toContain(reason);
      expect(existsSync(desktop)).toBe(true);
      expect(existsSync(restarted)).toBe(false);
      expect(existsSync(path.join(blocked.attempt, 'finished'))).toBe(true);
      expect(beforeUpdate.map(fileId)).toEqual([...originalIds.values()]);
      unlinkSync(desktop);
    }

    const deferred = prepareOnline(sparseVersion, entries, true);
    expect(run(wine, [sparse, '/S', '/BACKYARD_UPDATE=' + deferred.id],
      { ...environment, BACKYARD_TEST_UPDATE_BUSY: '1', BACKYARD_TEST_RESTARTED: windowsPath(restarted) }, 60_000).status).not.toBe(0);
    expect(existsSync(restarted)).toBe(false);
    expect(existsSync(path.join(deferred.attempt, 'finished'))).toBe(true);
    expect(beforeUpdate.map(fileId)).toEqual([...originalIds.values()]);

    const successful = prepareOnline(sparseVersion, entries, true);
    const successfulLog = path.join(artifacts, `${sequence}.install.log`);
    expect(run(wine, [sparse, '/S', '/BACKYARD_UPDATE=' + successful.id],
      { ...environment, BACKYARD_TEST_UPDATE_READY: '1' }, 60_000).status).toBe(0);
    const changed = new Set(['runtime/node/node.exe', desktopApp]);
    for (const [file, id] of originalIds) {
      if (changed.has(file)) expect(fileId(file)).not.toBe(id);
      else expect(fileId(file)).toBe(id);
    }
    expect(readFileSync(path.join(installed, desktopApp), 'utf8')).toBe(sparseVersion);
    expect(readFileSync(path.join(installed, 'runtime/node/node.exe')).subarray(-sparseVersion.length).toString()).toBe(sparseVersion);
    expect(version()).toBe(sparseVersion);
    expect(existsSync(path.join(successful.attempt, 'committed'))).toBe(true);
    expect(readFileSync(successfulLog, 'utf8')).not.toContain('测试：请求显示在线更新成功弹窗');
    expect(existsSync(path.join(successful.attempt, 'transaction.ini'))).toBe(false);

    const compatible = prepareOnline(onlineVersion, undefined, true);
    const trialDesktop = path.join(workspace, 'desktop-during-trial');
    expect(run(wine, [online, '/S', '/BACKYARD_UPDATE=' + compatible.id],
      { ...environment, BACKYARD_TEST_DESKTOP: windowsPath(trialDesktop),
        BACKYARD_TEST_RESTARTED: windowsPath(restarted) }, 60_000).status).not.toBe(0);
    expect(existsSync(trialDesktop)).toBe(false);
    expect(existsSync(restarted)).toBe(true);
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.5');
    expect(existsSync(backup)).toBe(false);
    expect(existsSync(path.join(compatible.attempt, 'finished'))).toBe(true);

    const migrating = prepareOnline(onlineVersion);
    expect(run(wine, [online, '/S', '/BACKYARD_UPDATE=' + migrating.id],
      { ...environment, BACKYARD_TEST_DURABLE_UPGRADE: '1' }, 60_000).status).not.toBe(0);
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe(onlineVersion);
    expect(readFileSync(backup, 'utf8')).toBe('1.2.5');
    expect(JSON.parse(readFileSync(active, 'utf8')).id).toBe(migrating.id);
    expect(existsSync(path.join(migrating.attempt, 'finished'))).toBe(false);
    } finally {
      run(Bun.which('wineserver'), ['-k']);
    }
  }, 270_000,
);
