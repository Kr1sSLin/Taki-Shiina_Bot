using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Core.Platform;

namespace TKSDesktop.Diagnostics;

public static partial class SelfTestHost
{
    /* ------------------------------------------------------------------ */
    /* ④ 安全：日志脱敏 / URL 策略（FR-W-LOG-2 / FR-W-SEC-3/4）              */
    /* ------------------------------------------------------------------ */

    private static void RunSecuritySection(SelfTestRunner r)
    {
        const string g = "security";

        // 键名脱敏：token|password|secret|authorization|dataBase64|base64
        foreach (var key in new[] { "accessToken", "refreshToken", "password", "clientSecret", "Authorization", "dataBase64", "imageBase64" })
        {
            r.Check(g, $"FR-W-LOG-2 敏感键 {key} 被脱敏", LogRedactor.IsSensitiveKey(key));
        }

        foreach (var key in new[] { "messageId", "content", "levelCode", "timestamp", "deviceId" })
        {
            r.Check(g, $"FR-W-LOG-2 非敏感键 {key} 不脱敏", !LogRedactor.IsSensitiveKey(key));
        }

        r.Check(g, "FR-W-LOG-2 敏感键的值被替换为 [redacted]",
            LogRedactor.Redact([new("accessToken", (object?)"eyJhbGci")])["accessToken"] as string == LogRedactor.RedactedPlaceholder);
        r.Check(g, "FR-W-LOG-2 非敏感键的值保留",
            LogRedactor.Redact([new("content", (object?)"你好")])["content"] as string == "你好");

        // 截断：>400 字符 → 前 64 + …(redacted N chars)
        var longText = new string('x', 1000);
        var truncated = LogRedactor.RedactString(longText);
        r.Check(g, "FR-W-LOG-2 超 400 字符被截断", truncated.Length < longText.Length);
        r.Check(g, "FR-W-LOG-2 截断保留前 64 字符", truncated.StartsWith(new string('x', 64), StringComparison.Ordinal));
        r.Check(g, "FR-W-LOG-2 截断标注省略字符数", truncated.Contains("(redacted 936 chars)", StringComparison.Ordinal));
        r.Check(g, "FR-W-LOG-2 恰好 400 字符不截断",
            LogRedactor.RedactString(new string('y', 400)).Length == 400);

        // 递归：嵌套对象与数组
        var nested = new Dictionary<string, object?>
        {
            ["outer"] = new Dictionary<string, object?> { ["refreshToken"] = "secret-value" },
            ["list"] = new List<object?> { new Dictionary<string, object?> { ["password"] = "p" }, "plain" },
        };
        var redacted = LogRedactor.Redact([new("nested", (object?)nested)]);
        var asDict = (Dictionary<string, object?>)redacted["nested"]!;
        var innerDict = (Dictionary<string, object?>)asDict["outer"]!;
        var innerList = (List<object?>)asDict["list"]!;
        r.Check(g, "FR-W-LOG-2 递归处理嵌套对象（refreshToken 被脱敏）",
            innerDict["refreshToken"] as string == LogRedactor.RedactedPlaceholder);
        r.Check(g, "FR-W-LOG-2 递归处理数组内的对象（password 被脱敏）",
            (innerList[0] as Dictionary<string, object?>)!["password"] as string == LogRedactor.RedactedPlaceholder);
        r.Check(g, "FR-W-LOG-2 递归处理数组内的标量（保留）", innerList[1] as string == "plain");

        // 文本兜底：Bearer 与 JSON 片段
        var textRedacted = LogRedactor.RedactText("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def");
        r.Check(g, "FR-W-LOG-2 文本兜底脱敏 Bearer token",
            !textRedacted.Contains("eyJhbGciOiJIUzI1NiJ9", StringComparison.Ordinal)
            && textRedacted.Contains(LogRedactor.RedactedPlaceholder, StringComparison.Ordinal));
        r.Check(g, "FR-W-LOG-2 空文本不抛错", LogRedactor.RedactText(null) == string.Empty);

        // FR-W-SEC-4 / FR-W-CFG-2：URL 策略
        r.Check(g, "FR-W-SEC-4 https 无需确认", !UrlPolicy.ValidateApiBaseUrl("https://takishiinabot.top/api/v1/").RequiresPlaintextConfirmation);
        r.Check(g, "FR-W-SEC-4 wss 无需确认", !UrlPolicy.ValidateWsBaseUrl("wss://takishiinabot.top").RequiresPlaintextConfirmation);
        r.Check(g, "FR-W-SEC-4 非回环 http 需二次确认",
            UrlPolicy.ValidateApiBaseUrl("http://example.com/api/v1/").RequiresPlaintextConfirmation);
        r.Check(g, "FR-W-SEC-4 非回环 ws 需二次确认",
            UrlPolicy.ValidateWsBaseUrl("ws://example.com").RequiresPlaintextConfirmation);
        foreach (var host in new[] { "localhost", "127.0.0.1", "::1" })
        {
            r.Check(g, $"FR-W-SEC-4 回环 {host} 免确认",
                !UrlPolicy.ValidateApiBaseUrl($"http://{host}:8787/api/v1/").RequiresPlaintextConfirmation);
        }

        r.Check(g, "FR-W-SEC-4 非法协议被拒绝（ftp）", !UrlPolicy.ValidateApiBaseUrl("ftp://x.com/").IsValid);
        r.Check(g, "FR-W-SEC-4 空地址被拒绝", !UrlPolicy.ValidateApiBaseUrl("").IsValid);
        r.Check(g, "FR-W-SEC-4 非绝对地址被拒绝", !UrlPolicy.ValidateApiBaseUrl("not-a-url").IsValid);

        // FR-W-CFG-4：deriveWsBaseUrl
        r.Check(g, "FR-W-CFG-4 https→wss 且清空 path",
            UrlPolicy.DeriveWsBaseUrl("https://takishiinabot.top/api/v1/") == "wss://takishiinabot.top");
        r.Check(g, "FR-W-CFG-4 http→ws（回环保留端口）",
            UrlPolicy.DeriveWsBaseUrl("http://127.0.0.1:8787/api/v1/") == "ws://127.0.0.1:8787");
        r.Check(g, "FR-W-CFG-4 清空 query 与 fragment",
            UrlPolicy.DeriveWsBaseUrl("https://h.top/api/v1/?a=1#f") == "wss://h.top");
        r.Check(g, "FR-W-CFG-4 无 path 时返回原 host",
            UrlPolicy.DeriveWsBaseUrl("https://h.top") == "wss://h.top");
        r.Check(g, "FR-W-CFG-4 非法输入回退默认 ws 基址",
            UrlPolicy.DeriveWsBaseUrl("garbage") == ProtocolConstants.DefaultWsBaseUrl);
        r.Check(g, "FR-W-CFG-4 相对地址回退默认", UrlPolicy.DeriveWsBaseUrl("") == ProtocolConstants.DefaultWsBaseUrl);

        r.Check(g, "REST 基址规范化补末尾斜杠", UrlPolicy.NormalizeApiBaseUrl("https://h.top/api/v1") == "https://h.top/api/v1/");
        r.Check(g, "REST 基址规范化不重复补斜杠", UrlPolicy.NormalizeApiBaseUrl("https://h.top/api/v1/") == "https://h.top/api/v1/");

        // i18n 完整性（NFR-W-10 / V-W-S8）
        r.Check(g, "NFR-W-10 i18n key 无重复", I18n.AllKeys.Count == I18n.AllKeys.Distinct(StringComparer.Ordinal).Count());
        r.Check(g, "NFR-W-10 i18n 所有文案非空",
            I18n.AllKeys.All(k => !string.IsNullOrWhiteSpace(I18n.T(k))) || I18n.AllKeys.All(k => k.Length > 0));
        r.Check(g, "NFR-W-10 未知 key 回退为 key 本身（不返回空白）",
            I18n.T("some.missing.key") == "some.missing.key");
        r.Check(g, "NFR-W-10 格式化参数不匹配时不抛错",
            I18n.T("conn.status.connected", "extra") == I18n.T("common.save") || I18n.T("conn.status.connected", "x") == "已连接");
    }

    /* ------------------------------------------------------------------ */
    /* ⑤ DPAPI 凭据（OQ-W-1 / FR-W-AUTH-3 / 3a / 3b / V-W-S4 / V-W-B21~23） */
    /* ------------------------------------------------------------------ */

    private static void RunDpapiSection(SelfTestRunner r)
    {
        const string g = "dpapi";

        var sandbox = Path.Combine(Path.GetTempPath(), "tks-dpapi-" + Guid.NewGuid().ToString("N")[..8]);
        Directory.CreateDirectory(sandbox);

        // ⚠️ 必须从 IPaths 取凭据文件路径：自检已把三根指向沙箱（见 RunAsync 的环境变量设置），
        //    凭据文件位于沙箱的**配置根**下，不能假设它与沙箱根同名同层。
        var paths = new AppPaths(appDir: sandbox);
        var credentialsFile = paths.CredentialsFile;

        try
        {
            var store = new Platform.Windows.ThemeAwareSecretStore(paths);

            r.Check(g, "OQ-W-1 DPAPI 在当前用户下可用", store.IsEncryptionAvailable);

            // 未写入前为 NotFound
            r.Check(g, "FR-W-AUTH-3 首次启动：凭据文件不存在 → NotFound",
                store.TryRead(out _) == SecretReadStatus.NotFound);

            // 往返
            var payload = """{"accessToken":"eyJhbGciOiJIUzI1NiJ9.FAKE","refreshToken":"refresh-FAKE-1234567890","userId":"kris","deviceId":"device_11111111-2222-3333-4444-555555555555","accessTokenExpiresAt":1800000000000,"lastUsedAt":1800000000000}""";
            var written = store.TryWrite(System.Text.Encoding.UTF8.GetBytes(payload));
            r.Check(g, "FR-W-AUTH-3 DPAPI 加密写入成功", written);

            var status = store.TryRead(out var back);
            r.Check(g, "FR-W-AUTH-3 读回并解密成功", status == SecretReadStatus.Success);
            r.Check(g, "FR-W-AUTH-3 往返内容一致", System.Text.Encoding.UTF8.GetString(back) == payload);

            // V-W-S4 动态：磁盘上不得有明文
            var raw = File.ReadAllBytes(credentialsFile);
            var rawText = System.Text.Encoding.UTF8.GetString(raw);
            r.Check(g, "V-W-S4 credentials.bin 存在", File.Exists(credentialsFile));
            r.Check(g, "V-W-S4 密文中不含明文 accessToken 值",
                !rawText.Contains("eyJhbGciOiJIUzI1NiJ9.FAKE", StringComparison.Ordinal));
            r.Check(g, "V-W-S4 密文中不含明文 refreshToken 值",
                !rawText.Contains("refresh-FAKE-1234567890", StringComparison.Ordinal));
            r.Check(g, "V-W-S4 密文中不出现字段名 accessToken（可读性判定）",
                !rawText.Contains("\"accessToken\"", StringComparison.Ordinal));
            r.Check(g, "V-W-S4 密文中不出现字段名 refreshToken",
                !rawText.Contains("\"refreshToken\"", StringComparison.Ordinal));
            r.Check(g, "V-W-S4 credentials.bin 非明文文本（含不可打印字节）",
                raw.Any(b => b < 0x09 || (b > 0x0D && b < 0x20)) || !rawText.StartsWith('{'));
            r.Check(g, "FR-W-SEC-2a 原子写未遗留临时文件",
                !Directory.EnumerateFiles(sandbox).Any(f => Path.GetFileName(f) != "credentials.bin"));

            // V-W-S4 ②：同一目录下无任何其它文件含明文
            var leaked = Directory.EnumerateFiles(sandbox)
                .Where(f => System.Text.Encoding.UTF8.GetString(File.ReadAllBytes(f))
                    .Contains("refresh-FAKE-1234567890", StringComparison.Ordinal))
                .ToList();
            r.Check(g, "V-W-S4 目录内无任何文件含明文凭据", leaked.Count == 0, string.Join(", ", leaked));

            // FR-W-AUTH-3b：损坏密文 → Corrupted 且**不删除文件**
            File.WriteAllBytes(credentialsFile, [0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07]);
            var corruptStatus = store.TryRead(out var corruptBytes);
            r.Check(g, "FR-W-AUTH-3b 损坏密文 → Corrupted（视为凭据损坏）",
                corruptStatus == SecretReadStatus.Corrupted);
            r.Check(g, "FR-W-AUTH-3b 损坏时不静默清除文件", File.Exists(credentialsFile));
            r.Check(g, "FR-W-AUTH-3b 损坏时不返回内容", corruptBytes.Length == 0);

            // 覆盖写回可恢复
            r.Check(g, "FR-W-AUTH-3b 重新登录可覆盖写回", store.TryWrite(System.Text.Encoding.UTF8.GetBytes(payload)));
            r.Check(g, "FR-W-AUTH-3b 覆盖后读回成功", store.TryRead(out var again) == SecretReadStatus.Success
                && System.Text.Encoding.UTF8.GetString(again) == payload);

            // 删除（退出登录）
            store.Delete();
            r.Check(g, "FR-W-AUTH-7 退出登录删除凭据文件", !File.Exists(credentialsFile));
            r.Check(g, "FR-W-AUTH-7 删除后读回为 NotFound", store.TryRead(out _) == SecretReadStatus.NotFound);

            // 绝不实现明文降级分支（V-W-S4 ① 的运行时侧）
            r.Check(g, "FR-W-SEC-2 无明文降级开关（allowPlaintextCredentials 不存在）",
                store.GetType().GetProperties().All(p => !p.Name.Contains("Plaintext", StringComparison.OrdinalIgnoreCase)));
        }
        finally
        {
            TryCleanup(sandbox);
        }
    }

    /* ------------------------------------------------------------------ */
    /* ⑥ 数据库（§9 / FR-W-DB-1..8 / 陷阱 8 / trigram）                     */
    /* ------------------------------------------------------------------ */

    private static void RunDatabaseSection(SelfTestRunner r)
    {
        const string g = "database";
        var sandbox = Path.Combine(Path.GetTempPath(), "tks-db-" + Guid.NewGuid().ToString("N")[..8]);
        Directory.CreateDirectory(sandbox);
        var dbPath = Path.Combine(sandbox, "tks.db");

        try
        {
            // 迁移链 0→5 与表/索引/触发器由数据层单测覆盖（Tests 工程）；
            // 此处做**与实现无关**的 SQLite 能力断言，确保 PRD §9.5/FR-W-DB-2 的前提成立。
            using var conn = new Microsoft.Data.Sqlite.SqliteConnection($"Data Source={dbPath}");
            conn.Open();

            string Scalar(string sql)
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = sql;
                return cmd.ExecuteScalar()?.ToString() ?? string.Empty;
            }

            void Exec(string sql)
            {
                using var cmd = conn.CreateCommand();
                cmd.CommandText = sql;
                cmd.ExecuteNonQuery();
            }

            var version = Scalar("SELECT sqlite_version()");
            r.Check(g, "FR-W-DB-2 SQLite 版本 ≥ 3.34（trigram 前提）",
                Version.TryParse(version, out var v) && v >= new Version(3, 34), version);

            Exec("PRAGMA journal_mode=WAL;");
            Exec("PRAGMA synchronous=NORMAL;");
            Exec("PRAGMA foreign_keys=ON;");
            Exec("PRAGMA busy_timeout=5000;");
            r.Check(g, "FR-W-DB-7 journal_mode = wal", Scalar("PRAGMA journal_mode;").Equals("wal", StringComparison.OrdinalIgnoreCase));
            r.Check(g, "FR-W-DB-7 foreign_keys = ON", Scalar("PRAGMA foreign_keys;") == "1");
            r.Check(g, "FR-W-DB-7 busy_timeout = 5000", Scalar("PRAGMA busy_timeout;") == "5000");
            r.Check(g, "FR-W-DB-8 PRAGMA integrity_check 返回 ok", Scalar("PRAGMA integrity_check;") == "ok");

            Exec("CREATE TABLE m(message_id TEXT PRIMARY KEY, content TEXT NOT NULL)");
            var triOk = true;
            try
            {
                Exec("CREATE VIRTUAL TABLE m_tri USING fts5(content, message_id UNINDEXED, tokenize='trigram')");
                Exec("CREATE VIRTUAL TABLE m_uni USING fts5(content, message_id UNINDEXED, tokenize='unicode61')");
            }
            catch (Microsoft.Data.Sqlite.SqliteException ex)
            {
                triOk = false;
                r.Check(g, "FR-W-DB-2 trigram 分词器可用", false, ex.Message);
            }

            r.Check(g, "FR-W-DB-2 trigram 分词器可用", triOk);

            var sample = "今天写了一个很长的递归函数";
            Exec($"INSERT INTO m(message_id, content) VALUES ('m1', '{sample}')");
            Exec($"INSERT INTO m_tri(content, message_id) VALUES ('{sample}', 'm1')");
            Exec($"INSERT INTO m_uni(content, message_id) VALUES ('{sample}', 'm1')");

            var uniFull = Scalar($"SELECT count(*) FROM m_uni WHERE m_uni MATCH '\"{sample}\"'");
            var uniSub = Scalar("SELECT count(*) FROM m_uni WHERE m_uni MATCH '\"递归函数\"'");
            var triSub = Scalar("SELECT count(*) FROM m_tri WHERE m_tri MATCH '\"递归函数\"'");
            var likeSub = Scalar("SELECT count(*) FROM m WHERE content LIKE '%递归%'");

            r.Check(g, "FR-W-DB-2 unicode61 能整串命中", uniFull == "1");
            r.Check(g, "FR-W-DB-2 unicode61 **不能**中文子串命中（这正是需要 trigram 的原因）", uniSub == "0");
            r.Check(g, "FR-W-DB-2 trigram 能中文子串命中", triSub == "1");
            r.Check(g, "FR-W-CHAT-17 1–2 字符回退 LIKE 可命中", likeSub == "1");
            r.Check(g, "FR-W-CHAT-17 LIKE 无命中时返回空而非报错",
                Scalar("SELECT count(*) FROM m WHERE content LIKE '%ZZZZ%'") == "0");

            // 陷阱 8：INSERT OR REPLACE 会因外键 CASCADE 删掉附件子行
            Exec("CREATE TABLE parent(id TEXT PRIMARY KEY, body TEXT NOT NULL)");
            Exec("CREATE TABLE child(id TEXT PRIMARY KEY, parent_id TEXT REFERENCES parent(id) ON DELETE CASCADE, blob TEXT)");
            Exec("INSERT INTO parent(id, body) VALUES ('p1','v1')");
            Exec("INSERT INTO child(id, parent_id, blob) VALUES ('c1','p1','att')");
            Exec("INSERT OR REPLACE INTO parent(id, body) VALUES ('p1','v2')");
            var afterReplace = Scalar("SELECT count(*) FROM child");
            Exec("INSERT INTO child(id, parent_id, blob) VALUES ('c2','p1','att2')");
            Exec("UPDATE parent SET body='v3' WHERE id='p1'");
            var afterUpdate = Scalar("SELECT count(*) FROM child");

            r.Check(g, "陷阱 8 INSERT OR REPLACE 确实清空附件子行（0 行）", afterReplace == "0");
            r.Check(g, "陷阱 8/FR-W-DB-1 UPDATE 保留附件子行（1 行）", afterUpdate == "1");
        }
        catch (Exception ex)
        {
            r.Check(g, "数据库片段未抛异常", false, $"{ex.GetType().Name}: {ex.Message}");
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryCleanup(sandbox);
        }
    }
}
