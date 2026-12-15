import { expect, test } from 'bun:test';
import { spawn, spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { cpSync, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import path from 'node:path';

const wine = Bun.which('wine');
const compiler32 = Bun.which('i686-w64-mingw32-gcc');
const nsis = process.env.BOXTEAM_NSIS_BIN ?? Bun.which('makensis');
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
  if (GetEnvironmentVariableW(L"BOXTEAM_TEST_RM_FAILURE",NULL,0)) return 5;
  if (programFiles && GetEnvironmentVariableW(L"BOXTEAM_TEST_RESIDUAL_RUNTIME",NULL,0)) {
    *needed=5; return ERROR_MORE_DATA;
  }
  if (programFiles && GetEnvironmentVariableW(L"BOXTEAM_TEST_TRANSIENT_RUNTIME",NULL,0)) {
    SetEnvironmentVariableW(L"BOXTEAM_TEST_TRANSIENT_RUNTIME",NULL);
    *needed=1; return ERROR_MORE_DATA;
  }
  WCHAR desktop[MAX_PATH];
  if (GetEnvironmentVariableW(L"BOXTEAM_TEST_DESKTOP",desktop,MAX_PATH) &&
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
  if (FAILED(SHGetFolderPathW(NULL,desktop ? CSIDL_COMMON_DESKTOPDIRECTORY : CSIDL_COMMON_PROGRAMS,
                              NULL,SHGFP_TYPE_CURRENT,path))) return 20;
  wcscat(path,desktop ? L"\\BoxTeam.lnk" : L"\\BoxTeam\\BoxTeam.lnk");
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

int wmain(int argc, wchar_t **argv) {
  if (argc == 6 && wcscmp(argv[2],L"--worker") == 0) {
    if (GetFileAttributesW(argv[1]) == INVALID_FILE_ATTRIBUTES) return 74;
    if (wcscmp(argv[3],L"accept") == 0) return 0;
    if (wcscmp(argv[3],L"before-trial") == 0) {
      fputs(GetEnvironmentVariableW(L"BOXTEAM_TEST_DURABLE_UPGRADE",NULL,0) ? "migration" : "compatible",stdout);
      return 0;
    }
    if (wcscmp(argv[3],L"ready") == 0) return 75;
    if (wcscmp(argv[3],L"finish") == 0) {
      WCHAR active[MAX_PATH], finished[MAX_PATH];
      swprintf(active,MAX_PATH,L"%ls\\.boxteam-updates\\active.json",argv[4]);
      swprintf(finished,MAX_PATH,L"%ls\\finished",argv[5]);
      return MoveFileW(active,finished) ? 0 : 76;
    }
    return 77;
  }
  if (argc == 3 && wcscmp(argv[1],L"--shortcut-arguments") == 0) return shortcut_arguments(argv[2]);
  if (argc == 2 && wcscmp(argv[1],L"--version-from-registry") == 0) {
    wchar_t value[128]=L""; DWORD size=sizeof(value);
    LSTATUS result=RegGetValueW(HKEY_LOCAL_MACHINE,L"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\BoxTeam",L"DisplayVersion",RRF_RT_REG_SZ|RRF_SUBKEY_WOW6464KEY,NULL,value,&size);
    if(result == ERROR_SUCCESS) wprintf(L"%ls",value); return 0;
  }
  if (argc == 5 && wcscmp(argv[1],L"--lock") == 0) {
    HANDLE lock=CreateFileW(argv[2],FILE_LIST_DIRECTORY,FILE_SHARE_READ|FILE_SHARE_WRITE,NULL,OPEN_EXISTING,FILE_FLAG_BACKUP_SEMANTICS,NULL);
    if(lock==INVALID_HANDLE_VALUE)return 17;
    HANDLE ready=CreateFileW(argv[3],GENERIC_WRITE,FILE_SHARE_READ,NULL,CREATE_ALWAYS,FILE_ATTRIBUTE_NORMAL,NULL); CloseHandle(ready);
    for(int n=0;n<600 && GetFileAttributesW(argv[4])==INVALID_FILE_ATTRIBUTES;n++)Sleep(50);
    CloseHandle(lock);return 0;
  }
  if (argc == 4 && wcscmp(argv[3],L"--close-desktop") == 0) {
    WCHAR desktop[MAX_PATH];
    if (GetEnvironmentVariableW(L"BOXTEAM_TEST_DESKTOP_REJECT",NULL,0)) return 21;
    return GetEnvironmentVariableW(L"BOXTEAM_TEST_DESKTOP",desktop,MAX_PATH) && DeleteFileW(desktop) ? 0 : 9;
  }
  if (argc == 5 && wcscmp(argv[3],L"--preview-upgrade") == 0) {
    WCHAR failure[16];
    if (GetEnvironmentVariableW(L"BOXTEAM_TEST_UPGRADE_PREFLIGHT_FAILURE",failure,16)) {
      fputs("source_fanout workspace:user_local:5:fixture (applying)",stderr);
      return 1;
    }
    return 0;
  }
  wchar_t failure[16];
  if (GetEnvironmentVariableW(L"BOXTEAM_TEST_STOP_FAILURE",failure,16)) return 7;
  return 0;
}
`;

function windowsPath(file) { return 'Z:' + file.replaceAll('/', '\\'); }

// 真实系统 API 的退出行为另需 Windows 实机验收；不把 Wine 替身当成该证据。
test.skipIf(process.platform !== 'linux' || !wine || !compiler32 || !nsis)(
  '真实 NSIS 复用组件、修复同版本安装并按数据兼容性处理失败', async () => {
    const workspace = path.join(output, 'workspace', runId);
    const artifacts = path.join(output, 'artifacts', runId);
    const installed = path.join(workspace, 'BoxTeam-installed');
    const environment = { ...process.env, WINEPREFIX: path.join(workspace, 'wine'), WINEARCH: 'win64', WINEDEBUG: '-all',
      WINEDLLOVERRIDES: 'rstrtmgr=n;mscoree,mshtml=', BOXTEAM_HOME: windowsPath(path.join(workspace, 'user-home')),
      BOXTEAM_TEST_INSTALL_WRITE_FAILURE: '0' };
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
        const log = path.join(profiles, user, 'Temp/BoxTeam-install.log');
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
    // 在程序已经切换后模拟维护入口写入失败，只替换测试模板中的 I/O 边界。
    expect(installerSource).toContain(writeUninstaller);
    writeFileSync(template, installerSource.replace(writeUninstaller, [
      '  ReadEnvStr $0 "BOXTEAM_TEST_INSTALL_WRITE_FAILURE"',
      '  ${If} $0 == "1"',
      '    SetErrors',
      '  ${Else}',
      '  ' + writeUninstaller,
      '  ${EndIf}',
    ].join('\n')).replace(
      'MessageBox MB_ICONSTOP|MB_OK "$UpdateFailure$\\r$\\n安装日志：$TEMP\\BoxTeam-install.log"',
      '$& /SD IDOK', // 仅关闭 Wine 静默验收的错误弹窗。
    ));
    writeFileSync(path.join(templates, 'windows-lifecycle.mjs'), readFileSync('packaging/installers/windows-lifecycle.mjs'));
    // 明确替换 OS DLL 边界，不改变安装事务的任何指令或条件。
    writeFileSync(path.join(templates, 'windows-processes.nsh'), readFileSync('packaging/installers/windows-processes.nsh', 'utf8')
      .replaceAll('rstrtmgr::', windowsPath(path.join(workspace, 'rstrtmgr.dll')) + '::'));
    const builder = path.join(artifacts, 'compile.mjs');
    writeFileSync(builder, `import { compileWindowsInstaller } from ${JSON.stringify(new URL('./windows-package.mjs', import.meta.url).href)};
const [packageRoot, output, version, mode] = process.argv.slice(2);
await compileWindowsInstaller({ projectRoot: process.cwd(), packageRoot, output, version, online: mode === 'online' });
`);
    function build(version, online = false) {
      const payload = path.join(workspace, 'payload-' + version);
      const files = { 'runtime/version.txt': version, 'launcher/version.txt': version, 'runtime/runtime-manifest.json': '{}',
        'runtime/application/resources/branding/icon.ico': readFileSync('resources/branding/icon.ico'),
        'BoxTeam.exe': readFileSync(binary), 'BoxTeamDoctor.exe': readFileSync(binary),
        'runtime/desktop/boxteam.exe': readFileSync(binary), 'runtime/node/node.exe': readFileSync(binary),
        'runtime/python/python.exe': '同一解释器', 'runtime/python/Lib/site-packages/dependency/source.py': '同一依赖',
        'runtime/application/boxteam_plugin_sdk/source.py': version,
        'runtime/chromium/Bin/chrome.exe': '同一浏览器' };
      if (version === '1.2.3') files['runtime/obsolete.txt'] = '旧版已删除的程序文件';
      if (online) {
        files['launcher/windows-apply-update.mjs'] = '// 在线 worker 进程边界由 Windows fixture 接管。';
        // 这一案例更换所有组件，停旧后的数据判断由上面的 worker 替身提供。
        for (const file of ['runtime/desktop/boxteam.exe', 'runtime/node/node.exe', 'runtime/python/python.exe',
          'runtime/python/Lib/site-packages/dependency/source.py', 'runtime/chromium/Bin/chrome.exe']) {
          files[file] = Buffer.concat([Buffer.from(files[file]), Buffer.from(version)]);
        }
      }
      for (const [name, body] of Object.entries(files)) {
        const file = path.join(payload, name); mkdirSync(path.dirname(file), { recursive: true }); writeFileSync(file, body);
      }
      const setup = path.join(workspace, `setup-${version}.exe`);
      const result = run(process.execPath, [builder, payload, setup, version, ...(online ? ['online'] : [])],
        { ...environment, BOXTEAM_NSIS_BIN: nsis });
      if (result.status !== 0) throw new Error(result.stderr);
      return setup;
    }
    const first = build('1.2.3');
    const second = build('1.2.4');
    const third = build('1.2.5');
    try {
    const unregistered = path.join(workspace, 'unknown-installation');
    mkdirSync(path.join(unregistered, 'runtime'), { recursive: true });
    writeFileSync(path.join(unregistered, 'runtime/keep.txt'), '未登记文件');
    expect(run(wine, [first, '/S', '/D=' + windowsPath(unregistered)], environment, 90_000).status).not.toBe(0);
    expect(readFileSync(path.join(unregistered, 'runtime/keep.txt'), 'utf8')).toBe('未登记文件');
    const initial = run(wine, [first, '/S', '/D=' + windowsPath(installed)], environment, 90_000);
    expect(initial.status).toBe(0);
    for (const shortcut of ['desktop', 'start-menu']) {
      const args = run(wine, [binary, '--shortcut-arguments', shortcut]);
      expect(args.status).toBe(0);
      expect(args.stdout.trim()).toBe('--installed-tray --show-client');
    }
    const home = path.join(workspace, 'user-home');
    const userFile = path.join(installed, 'user-content/notes.txt');
    for (const file of [path.join(home, 'credentials.txt'), userFile, path.join(workspace, 'project/.boxteam/sessions/keep.json')]) {
      mkdirSync(path.dirname(file), { recursive: true }); writeFileSync(file, '用户数据原字节');
    }
    const version = () => run(wine, [binary, '--version-from-registry']).stdout.trim();
    expect(version()).toBe('1.2.3');
    unlinkSync(path.join(installed, 'runtime/.boxteam-components.ini'));
    expect(run(wine, [second, '/S']).status).toBe(0);
    expect(version()).toBe('1.2.4');
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.4');
    expect(existsSync(path.join(installed, 'runtime/obsolete.txt'))).toBe(false);
    expect(existsSync(path.join(installed, '.boxteam-previous'))).toBe(false);
    writeFileSync(path.join(installed, 'runtime/version.txt'), '需同版本修复');
    expect(run(wine, [second, '/S']).status).toBe(0);
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.4');
    expect(run(wine, [first, '/S']).status).not.toBe(0);
    expect(version()).toBe('1.2.4');
    const blockedPreviewLog = path.join(artifacts, `${sequence}.install.log`);
    const runningDesktop = path.join(workspace, 'desktop-during-preflight');
    writeFileSync(runningDesktop, '');
    expect(run(wine, [third, '/S'], { ...environment, BOXTEAM_TEST_DESKTOP: windowsPath(runningDesktop),
      BOXTEAM_TEST_UPGRADE_PREFLIGHT_FAILURE: '1' }).status).not.toBe(0);
    expect(existsSync(runningDesktop)).toBe(true);
    expect(readFileSync(blockedPreviewLog, 'utf8')).toContain('source_fanout workspace:user_local:5:fixture (applying)');
    expect(version()).toBe('1.2.4');
    expect(existsSync(path.join(installed, '.boxteam-incoming'))).toBe(false);
    for (const variable of ['BOXTEAM_TEST_STOP_FAILURE', 'BOXTEAM_TEST_RM_FAILURE']) {
      expect(run(wine, [third, '/S'], { ...environment, [variable]: '1' }).status).not.toBe(0);
      expect(version()).toBe('1.2.4');
      expect(readFileSync(path.join(installed, 'launcher/version.txt'), 'utf8')).toBe('1.2.4');
      expect(existsSync(path.join(installed, '.boxteam-incoming'))).toBe(false);
    }
    const residualLog = path.join(artifacts, `${sequence}.install.log`);
    expect(run(wine, [third, '/S'], { ...environment, BOXTEAM_TEST_RESIDUAL_RUNTIME: '1' }).status).not.toBe(0);
    expect(readFileSync(residualLog, 'utf8')).toContain('仍有 5 个进程使用此 BoxTeam 安装目录。若 BoxTeam 已关闭，请启动原版本');
    expect(version()).toBe('1.2.4');
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.4');
    expect(existsSync(path.join(installed, '.boxteam-incoming'))).toBe(false);
    const desktop = path.join(workspace, 'desktop-running');
    writeFileSync(desktop, '');
    const withDesktop = { ...environment, BOXTEAM_TEST_DESKTOP: windowsPath(desktop) };
    const rejectedDesktopLog = path.join(artifacts, `${sequence}.install.log`);
    expect(run(wine, [third, '/S'], { ...withDesktop, BOXTEAM_TEST_DESKTOP_REJECT: '1' }).status).not.toBe(0);
    expect(readFileSync(rejectedDesktopLog, 'utf8')).toContain('工作台没有同意关闭');
    expect(version()).toBe('1.2.4');
    expect(existsSync(desktop)).toBe(true);
    expect(existsSync(path.join(installed, '.boxteam-incoming'))).toBe(false);
    const ready = path.join(workspace, 'lock-ready');
    const release = path.join(workspace, 'release-lock');
    const locker = spawn(wine, [binary, '--lock', windowsPath(path.join(installed, 'runtime')), windowsPath(ready), windowsPath(release)], { env: environment, stdio: 'ignore' });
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
    const reused = ['runtime/node/node.exe', 'runtime/python/python.exe', 'runtime/python/Lib/site-packages/dependency/source.py'];
    const fileId = file => statSync(path.join(installed, file), { bigint: true }).ino;
    const previousIds = reused.map(fileId);
    expect(run(wine, [third, '/S'], { ...environment, BOXTEAM_TEST_INSTALL_WRITE_FAILURE: '1' }).status).not.toBe(0);
    expect(version()).toBe('1.2.4');
    expect(reused.map(fileId)).toEqual(previousIds);
    const sdk = path.join(installed, 'runtime/application/boxteam_plugin_sdk/source.py');
    expect(readFileSync(sdk, 'utf8')).toBe('1.2.4');
    expect(existsSync(path.join(installed, '.boxteam-previous'))).toBe(false);
    expect(existsSync(path.join(installed, '.boxteam-incoming'))).toBe(false);
    rmSync(path.join(installed, 'runtime/chromium'), { recursive: true });
    expect(run(wine, [third, '/S'], { ...withDesktop, BOXTEAM_TEST_TRANSIENT_RUNTIME: '1' }).status).toBe(0);
    expect(existsSync(desktop)).toBe(false);
    expect(version()).toBe('1.2.5');
    expect(reused.map(fileId)).toEqual(previousIds);
    expect(readFileSync(sdk, 'utf8')).toBe('1.2.5');
    expect(readFileSync(path.join(installed, 'runtime/chromium/Bin/chrome.exe'), 'utf8')).toBe('同一浏览器');
    const uninstaller = path.join(installed, 'Uninstall.exe');
    expect(run(wine, [uninstaller, '/S']).status).toBe(0);
    const uninstallDeadline = performance.now() + 10_000;
    // NSIS 从临时副本异步卸载；等待实际安装记录删除，而非启动器退出。
    while (version() !== '' && performance.now() < uninstallDeadline) await Bun.sleep(50);
    expect(version()).toBe('');
    expect(existsSync(path.join(installed, 'runtime'))).toBe(false);
    expect(existsSync(path.join(installed, 'launcher'))).toBe(false);
    for (const file of [path.join(home, 'credentials.txt'), userFile, path.join(workspace, 'project/.boxteam/sessions/keep.json')]) {
      expect(readFileSync(file, 'utf8')).toBe('用户数据原字节');
    }
    expect(run(wine, [third, '/S', '/D=' + windowsPath(installed)], environment, 90_000).status).toBe(0);
    const onlineVersion = '1.2.6';
    const online = build(onlineVersion, true);
    const updates = path.join(installed, '.boxteam-updates');
    const active = path.join(updates, 'active.json');
    const backup = path.join(installed, '.boxteam-previous', 'runtime/version.txt');
    const generation = readFileSync(path.join(installed, 'runtime/.boxteam-components.ini'), 'utf8')
      .match(/^generation=(.+)$/m)?.[1]?.trim();
    expect(generation).toBeTruthy();
    function prepareOnline() {
      const id = randomUUID();
      const attempt = path.join(updates, id);
      mkdirSync(attempt, { recursive: true });
      cpSync(path.join(workspace, 'payload-' + onlineVersion), path.join(attempt, 'payload'), { recursive: true });
      cpSync(binary, path.join(attempt, 'node.exe'));
      writeFileSync(path.join(attempt, 'transaction.ini'),
        Buffer.from(`\uFEFF[transaction]\r\nid=${id}\r\nfrom=${generation}\r\nto=${onlineVersion}\r\nhome=${environment.BOXTEAM_HOME}\r\ninstaller_pid=0\r\n`, 'utf16le'));
      writeFileSync(active, JSON.stringify({ id }));
      return { id, attempt };
    }
    const compatible = prepareOnline();
    expect(run(wine, [online, '/S', '/BOXTEAM_UPDATE=' + compatible.id], environment, 60_000).status).not.toBe(0);
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe('1.2.5');
    expect(existsSync(backup)).toBe(false);
    expect(existsSync(path.join(compatible.attempt, 'finished'))).toBe(true);

    const migrating = prepareOnline();
    expect(run(wine, [online, '/S', '/BOXTEAM_UPDATE=' + migrating.id],
      { ...environment, BOXTEAM_TEST_DURABLE_UPGRADE: '1' }, 60_000).status).not.toBe(0);
    expect(readFileSync(path.join(installed, 'runtime/version.txt'), 'utf8')).toBe(onlineVersion);
    expect(readFileSync(backup, 'utf8')).toBe('1.2.5');
    expect(JSON.parse(readFileSync(active, 'utf8')).id).toBe(migrating.id);
    expect(existsSync(path.join(migrating.attempt, 'finished'))).toBe(false);
    } finally {
      run(Bun.which('wineserver'), ['-k']);
    }
  }, 270_000,
);
