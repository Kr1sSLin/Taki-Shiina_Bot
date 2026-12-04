using System.Globalization;
using System.Text;
using TKSDesktop.App;

namespace TKSDesktop.Diagnostics;

/// <summary>单条自检断言结果。</summary>
public sealed record SelfTestItem(string Group, string Name, bool Passed, string? Detail);

/// <summary>自检汇总。</summary>
public sealed record SelfTestSummary(IReadOnlyList<SelfTestItem> Items)
{
    public int Total => Items.Count;

    public int Passed => Items.Count(i => i.Passed);

    public int Failed => Total - Passed;

    public bool AllPassed => Failed == 0;
}

/// <summary>
/// 自检运行器（PRD NFR-W-15 / FR-W-TEST-1 / §13.2 第 ③ 层）。
///
/// ⚠️ 硬要求：
/// <list type="bullet">
///   <item>**无图形界面**下可运行（不创建任何 `Window`）；</item>
///   <item>输出逐项 `PASS/FAIL` 与汇总计数；</item>
///   <item>**失败时退出码非 0**；</item>
///   <item>**不得**依赖「跳过失败项」达成全绿（FR-W-TEST-3 护栏）。</item>
/// </list>
/// </summary>
public sealed class SelfTestRunner
{
    private readonly List<SelfTestItem> _items = [];

    /// <summary>记录一条断言。</summary>
    public void Check(string group, string name, bool passed, string? detail = null)
        => _items.Add(new SelfTestItem(group, name, passed, detail));

    /// <summary>执行一段断言片段；片段内抛出的异常记为失败（**不中断整体自检**）。</summary>
    public void Section(string group, Action<SelfTestRunner> body)
    {
        try
        {
            body(this);
        }
        catch (Exception ex)
        {
            Check(group, $"{group} 片段未抛异常", false, $"{ex.GetType().Name}: {ex.Message}");
        }
    }

    public SelfTestSummary BuildSummary() => new(_items);
}

/// <summary>
/// 自检宿主入口（`TKSDesktop.exe --selftest`）。
/// </summary>
public static partial class SelfTestHost
{
    /// <summary>自检使用的沙箱根目录（避免污染真实用户数据）。</summary>
    private static string SandboxRoot => Path.Combine(
        Environment.GetEnvironmentVariable("TKS_SELFTEST_DIR")
            ?? Path.GetTempPath(),
        "tks-selftest-" + Guid.NewGuid().ToString("N")[..8]);

    public static async Task<int> RunAsync(CliOptions options)
    {
        var runner = new SelfTestRunner();
        var sandbox = SandboxRoot;

        try
        {
            Directory.CreateDirectory(sandbox);

            // 用环境变量把三根指向沙箱（FR-W-DSK-14 要求环境变量优先生效，这本身即被测项）。
            Environment.SetEnvironmentVariable(AppPaths.EnvConfigDir, Path.Combine(sandbox, "config"));
            Environment.SetEnvironmentVariable(AppPaths.EnvDataDir, Path.Combine(sandbox, "data"));
            Environment.SetEnvironmentVariable(AppPaths.EnvStateDir, Path.Combine(sandbox, "state"));

            RunPathsSection(runner, sandbox);
            RunContractsSection(runner);
            RunFrameParserSection(runner);
            RunSecuritySection(runner);
            RunDpapiSection(runner);
            RunDatabaseSection(runner);
            RunConfigSection(runner);
            RunGamificationSection(runner);
            runner.Section("资源清单", r =>
            {
                var audit = Views.AssetValidation.Audit(Path.Combine(AppContext.BaseDirectory, Views.AssetProvider.ManifestRelativePath));
                r.Check("资源清单", "所有正式资源存在且尺寸匹配", audit.Errors.Count == 0, string.Join("; ", audit.Errors));
                r.Check("资源清单", "占位资源不计入正式通过数", audit.Total == audit.Placeholder + audit.FinalPassed,
                    $"total={audit.Total}, placeholder={audit.Placeholder}, finalPassed={audit.FinalPassed}");
            });

            await RunIntegrationSectionAsync(runner).ConfigureAwait(false);
        }
        catch (Exception ex)
        {
            runner.Check("自检宿主", "整体执行未崩溃", false, $"{ex.GetType().Name}: {ex.Message}");
        }
        finally
        {
            TryCleanup(sandbox);
        }

        var summary = runner.BuildSummary();
        PrintReport(summary);

        // FR-W-TEST-1：失败时退出码非 0
        return summary.AllPassed ? 0 : 1;
    }

    /* ------------------------------------------------------------------ */
    /* ① 路径与环境变量（FR-W-DSK-12 / FR-W-DSK-14 / §14.4）                */
    /* ------------------------------------------------------------------ */

    private static void RunPathsSection(SelfTestRunner r, string sandbox)
    {
        const string g = "paths";
        var paths = new AppPaths(appDir: sandbox);

        r.Check(g, "环境变量 TKS_CONFIG_DIR 优先于默认路径",
            paths.ConfigDir.StartsWith(sandbox, StringComparison.OrdinalIgnoreCase), paths.ConfigDir);
        r.Check(g, "环境变量 TKS_DATA_DIR 优先于默认路径",
            paths.DataDir.StartsWith(sandbox, StringComparison.OrdinalIgnoreCase), paths.DataDir);
        r.Check(g, "环境变量 TKS_STATE_DIR 优先于默认路径",
            paths.StateDir.StartsWith(sandbox, StringComparison.OrdinalIgnoreCase), paths.StateDir);
        r.Check(g, "日志目录位于状态根下", paths.LogsDir.StartsWith(paths.StateDir, StringComparison.OrdinalIgnoreCase));
        r.Check(g, "附件目录位于数据根下", paths.AttachmentsDir.StartsWith(paths.DataDir, StringComparison.OrdinalIgnoreCase));
        r.Check(g, "凭据文件名为 credentials.bin",
            Path.GetFileName(paths.CredentialsFile) == "credentials.bin", paths.CredentialsFile);
        r.Check(g, "数据库文件名为 tks.db", Path.GetFileName(paths.DatabaseFile) == "tks.db");

        paths.EnsureDirectories();
        r.Check(g, "启动创建全部目录（配置/数据/状态/日志/附件）",
            Directory.Exists(paths.ConfigDir) && Directory.Exists(paths.DataDir)
            && Directory.Exists(paths.StateDir) && Directory.Exists(paths.LogsDir)
            && Directory.Exists(paths.AttachmentsDir));

        // 附件路径越界校验（FR-W-SEC-6 / EDGE-W-29）
        var inside = Path.Combine(paths.AttachmentsDir, "a.png");
        var outside = Path.Combine(sandbox, "outside.png");
        var traversal = Path.Combine(paths.AttachmentsDir, "..", "..", "escape.png");
        r.Check(g, "附件路径校验：目录内路径被接受", paths.IsInsideAttachments(inside));
        r.Check(g, "附件路径校验：目录外路径被拒绝", !paths.IsInsideAttachments(outside));
        r.Check(g, "附件路径校验：`..` 越界被拒绝", !paths.IsInsideAttachments(traversal));
        r.Check(g, "附件路径校验：空路径被拒绝", !paths.IsInsideAttachments(null));

        // 便携版判定：有 portable.flag 即为便携版
        var portableDir = Path.Combine(sandbox, "portable");
        Directory.CreateDirectory(portableDir);
        File.WriteAllText(Path.Combine(portableDir, "portable.flag"), "portable");
        r.Check(g, "portable.flag 存在 ⇒ 判定为便携版", AppPaths.DetectPortable(portableDir));

        var nonPortableDir = Path.Combine(sandbox, "nonportable");
        Directory.CreateDirectory(nonPortableDir);
        r.Check(g, "无标记且无 data 子目录 ⇒ 判定为安装版", !AppPaths.DetectPortable(nonPortableDir));
    }

    /* ------------------------------------------------------------------ */

    private static void PrintReport(SelfTestSummary summary)
    {
        var sb = new StringBuilder();
        sb.AppendLine();
        sb.AppendLine("TKS Desktop 自检报告（--selftest，无图形界面）");
        sb.AppendLine(new string('=', 72));

        foreach (var group in summary.Items.GroupBy(i => i.Group))
        {
            sb.AppendLine();
            sb.AppendLine($"[{group.Key}]");
            foreach (var item in group)
            {
                var mark = item.Passed ? "PASS" : "FAIL";
                sb.AppendLine(string.Create(
                    CultureInfo.InvariantCulture,
                    $"  {mark}  {item.Name}{(string.IsNullOrEmpty(item.Detail) ? string.Empty : "  :: " + item.Detail)}"));
            }
        }

        sb.AppendLine();
        sb.AppendLine(new string('-', 72));
        sb.AppendLine(string.Create(
            CultureInfo.InvariantCulture,
            $"合计 {summary.Total} 项：通过 {summary.Passed}，失败 {summary.Failed}"));
        sb.AppendLine(summary.AllPassed ? "结果：ALL PASS" : "结果：FAILED（退出码 1）");

        // 控制台可能为 WinExe（无控制台附着），因此同时写 stderr 与文件，保证 CI 可捕获。
        var text = sb.ToString();
        try
        {
            Console.Out.Write(text);
            Console.Out.Flush();
        }
        catch (IOException)
        {
            // 无控制台时不阻断。
        }

        try
        {
            Console.Error.Write(text);
            Console.Error.Flush();
        }
        catch (IOException)
        {
            // 同上。
        }

        try
        {
            var path = Path.Combine(Path.GetTempPath(), "tks-selftest-result.txt");
            File.WriteAllText(path, text, Encoding.UTF8);
            Console.Out.WriteLine($"报告已写入：{path}");
        }
        catch (IOException)
        {
            // 写报告失败不影响退出码。
        }
    }

    private static void TryCleanup(string dir)
    {
        try
        {
            if (Directory.Exists(dir))
            {
                Directory.Delete(dir, recursive: true);
            }
        }
        catch (Exception)
        {
            // 清理失败不影响结果。
        }
    }
}
