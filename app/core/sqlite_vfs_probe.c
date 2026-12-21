/* 由当前连接提供 SQLite API，不链接或加载另一份 SQLite。 */
#include <sqlite3ext.h>

/* Apple SDK 会禁用扩展重定向宏，直接使用连接传入的 API 表。 */
static const sqlite3_api_routines *sqlite_api;

static void max_pathname(sqlite3_context *context, int argc, sqlite3_value **argv) {
    sqlite3_vfs *vfs = sqlite_api->vfs_find(0);
    (void)argc;
    (void)argv;
    if (!vfs || vfs->iVersion < 1 || vfs->szOsFile < 0 || vfs->mxPathname < 1) {
        sqlite_api->result_error(context, "SQLite default VFS header is invalid", -1);
        return;
    }
    sqlite_api->result_int(context, vfs->mxPathname);
}

int sqlite3_extension_init(
    sqlite3 *database, char **error, const sqlite3_api_routines *api
) {
    (void)error;
    sqlite_api = api;
    return api->create_function(
        database, "backyard_vfs_max_pathname", 0,
        SQLITE_UTF8 | SQLITE_DIRECTONLY, 0, max_pathname, 0, 0
    );
}
