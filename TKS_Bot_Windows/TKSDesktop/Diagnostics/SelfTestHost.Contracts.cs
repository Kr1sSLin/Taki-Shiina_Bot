using TKSDesktop.App;
using TKSDesktop.Contracts;

namespace TKSDesktop.Diagnostics;

public static partial class SelfTestHost
{
    /* ------------------------------------------------------------------ */
    /* ② 契约常量（C-1 / C-2 / C-3 / C-5 / C-6 / V-W-S5 / V-W-S6）          */
    /* ------------------------------------------------------------------ */

    private static void RunContractsSection(SelfTestRunner r)
    {
        const string g = "contracts";

        // C-3：通知 ID 必须按 Android 基准（V-W-S5）
        r.Check(g, "C-3 通知 ID CHAT=1002", (int)SemanticNotificationId.Chat == 1002);
        r.Check(g, "C-3 通知 ID GREETING=1003", (int)SemanticNotificationId.Greeting == 1003);
        r.Check(g, "C-3 通知 ID ERROR=1004", (int)SemanticNotificationId.Error == 1004);
        r.Check(g, "C-3 通知 ID REMINDER=1005", (int)SemanticNotificationId.Reminder == 1005);
        r.Check(g, "C-3 通知 ID LEVEL=1006", (int)SemanticNotificationId.Level == 1006);
        r.Check(g, "C-3 通知 ID STREAK=1007", (int)SemanticNotificationId.Streak == 1007);
        r.Check(g, "C-3 通知 ID PROGRESS=1008", (int)SemanticNotificationId.Progress == 1008);
        r.Check(g, "C-3 语义 ID 数量为 7（不多不少）", SemanticNotificationIds.All.Count == 7);
        r.Check(g, "C-3 同类通知替换：各语义 ID 的 ToastTag 互不相同",
            SemanticNotificationIds.All.Select(i => i.ToastTag()).Distinct(StringComparer.Ordinal).Count() == 7);

        // C-2：协议常量数值
        r.Check(g, "C-2 心跳 25s", ProtocolConstants.HeartbeatIntervalMs == 25_000);
        r.Check(g, "C-2 重连退避基数 1s", ProtocolConstants.ReconnectBaseMs == 1_000);
        r.Check(g, "C-2 重连退避上限 60s", ProtocolConstants.ReconnectMaxMs == 60_000);
        r.Check(g, "C-2 重连最多 15 次", ProtocolConstants.ReconnectMaxAttempts == 15);
        r.Check(g, "C-2 WS 关闭码 4001", ProtocolConstants.WsCloseInvalidToken == 4001);

        // FR-W-NET-4 超时分级（陷阱 7）
        r.Check(g, "陷阱 7 常规 REST 超时 30s", ProtocolConstants.RestTimeoutMs == 30_000);
        r.Check(g, "陷阱 7 互动与 REST 降级超时 130s 且 > 60s（覆盖服务端外层等待 125s）",
            ProtocolConstants.InteractionTimeoutMs == 130_000 && ProtocolConstants.InteractionTimeoutMs > 60_000);
        r.Check(g, "流式超时 150s", ProtocolConstants.StreamingTimeoutMs == 150_000);
        r.Check(g, "连通性测试超时 10s", ProtocolConstants.ConnectivityTimeoutMs == 10_000);
        r.Check(g, "主动续签阈值 60s", ProtocolConstants.ProactiveRefreshThresholdMs == 60_000);
        r.Check(g, "免登录空闲上限 7 天", ProtocolConstants.OfflineCredentialMaxIdleMs == 7L * 24 * 60 * 60 * 1000);

        // 图片约束（与服务端 VISION_* 一致）
        r.Check(g, "图片数上限 3", ProtocolConstants.MaxImageCount == 3);
        r.Check(g, "单图上限 20MB", ProtocolConstants.MaxImageBytes == 20L * 1024 * 1024);
        r.Check(g, "附件总量上限 24MB（413 防御）", ProtocolConstants.MaxTotalAttachmentBytes == 24L * 1024 * 1024);
        r.Check(g, "总量上限 < 3×单图上限（说明确实在收敛 base64 膨胀）",
            ProtocolConstants.MaxTotalAttachmentBytes < ProtocolConstants.MaxImageCount * ProtocolConstants.MaxImageBytes);
        r.Check(g, "允许的 MIME 恰为 jpeg/png",
            ProtocolConstants.AllowedImageMime.Length == 2
            && ProtocolConstants.AllowedImageMime.Contains("image/jpeg")
            && ProtocolConstants.AllowedImageMime.Contains("image/png"));

        // C-5：历史分隔符
        r.Check(g, "C-5 分隔符常量与后端一致",
            ProtocolConstants.HistorySeparator == "──── 新的一天 ────");
        r.Check(g, "C-5 IsHistorySeparator 识别分隔符", ProtocolConstants.IsHistorySeparator("──── 新的一天 ────"));
        r.Check(g, "C-5 IsHistorySeparator 容忍前后空白", ProtocolConstants.IsHistorySeparator("  ──── 新的一天 ────\n"));
        r.Check(g, "C-5 IsHistorySeparator 不误判普通文本", !ProtocolConstants.IsHistorySeparator("今天天气不错"));
        r.Check(g, "C-5 IsHistorySeparator 不误判空/空白", !ProtocolConstants.IsHistorySeparator("  ") && !ProtocolConstants.IsHistorySeparator(null));

        // 历史/同步与提醒阈值
        r.Check(g, "同步 limit 300", ProtocolConstants.SyncLimit == 300);
        r.Check(g, "服务端历史上限 300", ProtocolConstants.ServerHistoryLimit == 300);
        r.Check(g, "首屏本地加载 50 条", ProtocolConstants.LocalFirstPageSize == 50);
        r.Check(g, "过期提醒阈值 30 分钟", ProtocolConstants.ReminderStaleMs == 30L * 60 * 1000);
        r.Check(g, "通知正文截断 160 字符", ProtocolConstants.NotificationBodyMaxChars == 160);
        r.Check(g, "日志保留 7 天", ProtocolConstants.LogRetentionDays == 7);
        r.Check(g, "日志单文件上限 10MB", ProtocolConstants.LogMaxFileBytes == 10L * 1024 * 1024);
        r.Check(g, "附件磁盘预留 64MB", ProtocolConstants.AttachmentFreeSpaceReserveBytes == 64L * 1024 * 1024);
        r.Check(g, "会话 ID 为 default_session", ProtocolConstants.DefaultSessionId == "default_session");
        r.Check(g, "默认全局快捷键 Ctrl+Alt+T", ProtocolConstants.DefaultGlobalShortcut == "Control+Alt+T");
        r.Check(g, "AUMID 为 TKSDesktop（不带点，§14.2）",
            ProtocolConstants.Aumid == "TKSDesktop" && !ProtocolConstants.Aumid.Contains('.', StringComparison.Ordinal));
        r.Check(g, "两个同步游标 key 独立且不同",
            ProtocolConstants.CursorKeyChat != ProtocolConstants.CursorKeyMemory
            && ProtocolConstants.CursorKeyChat == "chat" && ProtocolConstants.CursorKeyMemory == "memory");

        // C-1：等级视觉（7 档 + NONE 兜底，V-W-B13 逐值）
        r.Check(g, "C-1 等级档位数量为 7", LevelVisuals.All.Count == 7);
        r.Check(g, "C-1 等级顺序 PANDA_LV1..LV7",
            LevelVisuals.All.Select(v => v.Code).SequenceEqual(
                new[] { "PANDA_LV1", "PANDA_LV2", "PANDA_LV3", "PANDA_LV4", "PANDA_LV5", "PANDA_LV6", "PANDA_LV7" }));
        r.Check(g, "C-1 LV1 初生熊猫 🥚 #D9D9D9→#BFC3C7 accent #B9BDC1 阈值 3",
            Match(LevelVisuals.All[0], "初生熊猫", "🥚", "#D9D9D9", "#BFC3C7", "#B9BDC1", 3));
        r.Check(g, "C-1 LV2 好奇宝宝 🌱 #C9E7A8→#8FCB6B accent #8FCB6B 阈值 7",
            Match(LevelVisuals.All[1], "好奇宝宝", "🌱", "#C9E7A8", "#8FCB6B", "#8FCB6B", 7));
        r.Check(g, "C-1 LV3 竹林新秀 🍃 #8FDCA0→#37A65C accent #37A65C 阈值 15",
            Match(LevelVisuals.All[2], "竹林新秀", "🍃", "#8FDCA0", "#37A65C", "#37A65C", 15));
        r.Check(g, "C-1 LV4 黑白骑士 🌊 #3E6FA8→#1B3B63 accent #2C5A8C 阈值 30",
            Match(LevelVisuals.All[3], "黑白骑士", "🌊", "#3E6FA8", "#1B3B63", "#2C5A8C", 30));
        r.Check(g, "C-1 LV5 功夫大师 ✨ #F7D774→#D8A32B accent #D8A32B 阈值 60",
            Match(LevelVisuals.All[4], "功夫大师", "✨", "#F7D774", "#D8A32B", "#D8A32B", 60));
        r.Check(g, "C-1 LV6 熊猫长老 💜 #B48CE0→#7A4FBF accent #8B5CD6 阈值 100",
            Match(LevelVisuals.All[5], "熊猫长老", "💜", "#B48CE0", "#7A4FBF", "#8B5CD6", 100));
        r.Check(g, "C-1 LV7 传奇熊猫 🌈 #FF6B6B→#FFD93D accent #FF8A5B 阈值 200 且动画",
            Match(LevelVisuals.All[6], "传奇熊猫", "🌈", "#FF6B6B", "#FFD93D", "#FF8A5B", 200)
            && LevelVisuals.All[6].Animated);
        r.Check(g, "C-1 NONE 兜底：中性称号「刚刚开始」+ 🐾",
            LevelVisuals.Default.Code == "NONE" && LevelVisuals.Default.FallbackName == "刚刚开始"
            && LevelVisuals.Default.Emoji == "🐾");

        // FR-W-LV-3 / EDGE-W-24：NONE、空、未知 code 都必须有非空兜底（不得空标题/空徽章）
        foreach (var code in new string?[] { "NONE", "", "  ", null, "UNKNOWN_LV99" })
        {
            var visual = LevelVisuals.Resolve(code);
            r.Check(g, $"C-1 兜底：Resolve({code ?? "null"}) 返回非空称号与 emoji",
                !string.IsNullOrWhiteSpace(visual.FallbackName) && !string.IsNullOrWhiteSpace(visual.Emoji)
                && !string.IsNullOrWhiteSpace(visual.Accent));
        }

        r.Check(g, "FR-W-LV-3 服务端 levelName 为空时回退本地兜底称号",
            LevelVisuals.ResolveDisplayName("PANDA_LV4", "") == "黑白骑士"
            && LevelVisuals.ResolveDisplayName("NONE", null) == "刚刚开始"
            && LevelVisuals.ResolveDisplayName("PANDA_LV1", "自定义称号") == "自定义称号");

        // C-6：错误码 14 个（V-W-S6）
        var required = new[] { 0, 40001, 40002, 40101, 40102, 40201, 40202, 40204, 40205, 40206, 40207, 40301, 40302, 50301, 5000 };
        r.Check(g, "C-6 必需错误码集合完整（15 个条目，含 0）",
            ErrorCatalog.RequiredApiCodes.OrderBy(x => x).SequenceEqual(required.OrderBy(x => x)));
        foreach (var code in required)
        {
            var info = ErrorCatalog.Resolve(code);
            r.Check(g, $"C-6 错误码 {code} 有非兜底 i18n key",
                info.I18nKey != ErrorCatalog.UnknownI18nKey && !string.IsNullOrWhiteSpace(info.I18nKey));
        }

        // 未知码必须有中性兜底（不得显示原始数字或空白）
        var unknown = ErrorCatalog.Resolve(987654);
        r.Check(g, "C-6 未知数字码回退中性 key", unknown.I18nKey == ErrorCatalog.UnknownI18nKey);
        var unknownText = I18n.T(unknown.I18nKey);
        r.Check(g, "C-6 未知码文案非空且不含原始数字",
            !string.IsNullOrWhiteSpace(unknownText) && !unknownText.Contains("987654", StringComparison.Ordinal));
        r.Check(g, "C-6 未知字符串码回退中性 key",
            ErrorCatalog.Resolve("SOME_FUTURE_CODE").I18nKey == ErrorCatalog.UnknownI18nKey);
        r.Check(g, "C-6 空码回退中性 key",
            ErrorCatalog.Resolve((string?)null).I18nKey == ErrorCatalog.UnknownI18nKey);

        // 服务端 WS 错误码全部已登记
        foreach (var code in new[]
                 {
                     ErrorCatalog.InvalidJson, ErrorCatalog.UnknownType, ErrorCatalog.EmptyMessage,
                     ErrorCatalog.VisionImageCountExceeded, ErrorCatalog.VisionInvalidMime,
                     ErrorCatalog.VisionInvalidBase64, ErrorCatalog.VisionImageTooLarge,
                     ErrorCatalog.GeminiNotConfigured, ErrorCatalog.AiTimeout, ErrorCatalog.InternalError,
                 })
        {
            r.Check(g, $"C-6 WS 错误码 {code} 已登记",
                ErrorCatalog.Resolve(code).I18nKey != ErrorCatalog.UnknownI18nKey);
        }

        // 客户端自有错误码
        r.Check(g, "C-6 客户端错误码 SEND_FAILED / TIMEOUT / CONNECTION_LOST 已登记",
            ErrorCatalog.Resolve(ProtocolConstants.ClientErrorSendFailed).I18nKey != ErrorCatalog.UnknownI18nKey
            && ErrorCatalog.Resolve(ProtocolConstants.ClientErrorTimeout).I18nKey != ErrorCatalog.UnknownI18nKey
            && ErrorCatalog.Resolve(ProtocolConstants.ClientErrorConnectionLost).I18nKey != ErrorCatalog.UnknownI18nKey);

        // 「仅 401/403 才清凭据」（FR-W-AUTH-4 / EDGE-W-2）
        r.Check(g, "FR-W-AUTH-4 仅 401/403 清凭据",
            ErrorCatalog.ShouldClearCredentials(401) && ErrorCatalog.ShouldClearCredentials(403)
            && !ErrorCatalog.ShouldClearCredentials(200) && !ErrorCatalog.ShouldClearCredentials(500)
            && !ErrorCatalog.ShouldClearCredentials(null));
        r.Check(g, "FR-W-AUTH-4 鉴权类错误码判定",
            ErrorCatalog.IsAuthFailure(40101) && ErrorCatalog.IsAuthFailure(40102)
            && !ErrorCatalog.IsAuthFailure(40201) && !ErrorCatalog.IsAuthFailure(null));

        // 全部已登记错误码都有对应文案（i18n 完整性）
        var missingText = ErrorCatalog.All
            .Where(i => i.I18nKey != ErrorCatalog.UnknownI18nKey)
            .Where(i => !I18n.Has(i.I18nKey))
            .Select(i => i.I18nKey)
            .ToList();
        r.Check(g, "C-6 全部错误码在 i18n 资源中均有文案",
            missingText.Count == 0, string.Join(", ", missingText));

        // 生成成功码不算失败
        r.Check(g, "C-6 code 0 表示成功且不可重试",
            ErrorCatalog.Resolve(0).Key == "0" && !ErrorCatalog.Resolve(0).Retryable);
    }

    private static bool Match(LevelVisual v, string name, string emoji, string from, string to, string accent, int threshold)
        => v.FallbackName == name && v.Emoji == emoji && v.GradientFrom == from && v.GradientTo == to
           && v.Accent == accent && v.FallbackThresholdDays == threshold;

    /* ------------------------------------------------------------------ */
    /* ③ WS 帧解析（陷阱 1 / 2 / 6 / NFR-W-12）                            */
    /* ------------------------------------------------------------------ */

    private static void RunFrameParserSection(SelfTestRunner r)
    {
        const string g = "ws-frames";

        // 陷阱 2：pong 是顶层 {type, timestamp}，无 payload
        var pong = WsFrameParser.Parse("""{"type":"pong","timestamp":1700000000123}""");
        r.Check(g, "陷阱 2 pong 解析为已知帧", pong.Kind == WsFrameParseKind.Known);
        r.Check(g, "陷阱 2 pong 顶层 timestamp 可读",
            pong.Frame is WsPongFrame p && p.Timestamp == 1700000000123L);
        var pongWithPayload = WsFrameParser.Parse("""{"type":"pong","timestamp":42,"payload":{"x":1}}""");
        r.Check(g, "陷阱 2 pong 带多余 payload 仍不抛错",
            pongWithPayload.Kind == WsFrameParseKind.Known && pongWithPayload.Frame is WsPongFrame);

        // 陷阱 1：chat.message.echo / chat.reply.stream 的 requestId 在顶层
        var echo = WsFrameParser.Parse(
            """{"type":"chat.message.echo","requestId":"req-1","payload":{"content":"hi","imageCount":0,"timestamp":100,"originDeviceId":"d2"}}""");
        r.Check(g, "陷阱 1 echo 顶层 requestId 可读",
            echo.Frame is WsEchoFrame e && e.RequestId == "req-1" && e.Payload.Content == "hi");

        var stream = WsFrameParser.Parse(
            """{"type":"chat.reply.stream","requestId":"req-9","payload":{"delta":"你","done":false,"contentType":"text","modelProvider":"deepseek"}}""");
        r.Check(g, "陷阱 1 流式帧顶层 requestId 可读",
            stream.Frame is WsReplyStreamFrame s && s.RequestId == "req-9" && s.Payload.Delta == "你");

        var done = WsFrameParser.Parse(
            """{"type":"chat.reply.stream","requestId":"req-9","payload":{"delta":"","done":true,"messageId":"m-1","finalContent":"a\nb","timestamp":5000,"contentType":"text","modelProvider":"deepseek","requestIds":["req-9","req-8"],"timerInstruction":{"target":"02:00","text":"两点了"},"messageKind":"interaction","interactionItemName":"手柄","interactionItemIcon":"🎮"}}""");
        r.Check(g, "done 帧：messageId/finalContent/timestamp 可读",
            done.Frame is WsReplyStreamFrame d && d.Payload.Done && d.Payload.MessageId == "m-1"
            && d.Payload.FinalContent == "a\nb" && d.Payload.Timestamp == 5000);
        r.Check(g, "FR-W-CHAT-7 done 帧带 requestIds 全部被合并的用户消息",
            done.Frame is WsReplyStreamFrame d2 && d2.Payload.RequestIds is { Count: 2 }
            && d2.Payload.RequestIds[0] == "req-9" && d2.Payload.RequestIds[1] == "req-8");
        r.Check(g, "FR-W-REM-1 只消费服务端解析后的 timerInstruction",
            done.Frame is WsReplyStreamFrame d3 && d3.Payload.TimerInstruction?.Target == "02:00"
            && d3.Payload.TimerInstruction?.Text == "两点了");
        r.Check(g, "FR-W-INT-6/12 互动标记字段可读（messageKind/itemName/itemIcon）",
            done.Frame is WsReplyStreamFrame d4 && d4.Payload.MessageKind == "interaction"
            && d4.Payload.InteractionItemName == "手柄" && d4.Payload.InteractionItemIcon == "🎮");

        // 陷阱 6：4001 判定
        r.Check(g, "陷阱 6 4001 判定为鉴权失败", WsFrameParser.IsAuthFailureClose(4001));
        r.Check(g, "陷阱 6 正常关闭码不算鉴权失败", !WsFrameParser.IsAuthFailureClose(1000));
        r.Check(g, "陷阱 6 无关闭码不算鉴权失败", !WsFrameParser.IsAuthFailureClose(null));

        // NFR-W-12 / FR-W-NET-2：未知 type 与非法 JSON 必须被忽略而非抛错
        var unknown = WsFrameParser.Parse("""{"type":"future.feature.event","payload":{"whatever":true}}""");
        r.Check(g, "NFR-W-12 未知 type 返回 UnknownType 不抛错",
            unknown.Kind == WsFrameParseKind.UnknownType && unknown.Frame is null);
        r.Check(g, "NFR-W-12 未知 type 保留原始 type 供 debug 日志", unknown.RawType == "future.feature.event");
        r.Check(g, "NFR-W-12 非法 JSON 返回 InvalidJson 不抛错",
            WsFrameParser.Parse("{not json").Kind == WsFrameParseKind.InvalidJson);
        r.Check(g, "NFR-W-12 空帧返回 InvalidJson 不抛错",
            WsFrameParser.Parse("").Kind == WsFrameParseKind.InvalidJson && WsFrameParser.Parse(null).Kind == WsFrameParseKind.InvalidJson);
        r.Check(g, "NFR-W-12 JSON 数组根被拒绝且不抛错",
            WsFrameParser.Parse("[1,2,3]").Kind == WsFrameParseKind.InvalidJson);
        r.Check(g, "NFR-W-12 缺 type 视为未知帧",
            WsFrameParser.Parse("""{"payload":{}}""").Kind == WsFrameParseKind.UnknownType);
        r.Check(g, "NFR-W-12 未知字段被忽略（已知帧仍能解析）",
            WsFrameParser.Parse("""{"type":"pong","timestamp":1,"brandNewField":{"nested":1}}""").Kind == WsFrameParseKind.Known);

        // chat.queued / chat.typing / bot.error / auth.expired
        var queued = WsFrameParser.Parse("""{"type":"chat.queued","requestId":"r1","payload":{"debounceWindowSec":8.0}}""");
        r.Check(g, "FR-W-CHAT-15 chat.queued 的 debounceWindowSec 用下发值",
            queued.Frame is WsQueuedFrame q && Math.Abs(q.Payload.DebounceWindowSec - 8.0) < 0.001);
        r.Check(g, "EDGE-W-17 debounceWindowSec 不在客户端硬编码（下发 20 亦能读到）",
            WsFrameParser.Parse("""{"type":"chat.queued","payload":{"debounceWindowSec":20}}""")
                is { Frame: WsQueuedFrame q2 } && Math.Abs(q2.Payload.DebounceWindowSec - 20.0) < 0.001);

        var typing = WsFrameParser.Parse("""{"type":"chat.typing","payload":{"typing":true,"stage":"vision"}}""");
        r.Check(g, "FR-W-CHAT-14 chat.typing stage 透传",
            typing.Frame is WsTypingFrame t && t.Payload.Typing && t.Payload.Stage == "vision");
        r.Check(g, "FR-W-CHAT-14 无 stage 的 typing 帧可用通用文案",
            WsFrameParser.Parse("""{"type":"chat.typing","payload":{"typing":false}}""")
                is { Frame: WsTypingFrame t2 } && t2.Payload.Stage is null);

        var botError = WsFrameParser.Parse(
            """{"type":"bot.error","requestId":"r5","payload":{"errorCode":"AI_TIMEOUT","message":"timeout","requestIds":["r5"],"timestamp":7}}""");
        r.Check(g, "bot.error 的 errorCode 与 requestIds 可读",
            botError.Frame is WsBotErrorFrame be && be.Payload.ErrorCode == "AI_TIMEOUT"
            && be.Payload.RequestIds is { Count: 1 } && be.Payload.RequestIds[0] == "r5");

        var authExpired = WsFrameParser.Parse("""{"type":"auth.expired","payload":{"reason":"invalid_token","timestamp":9}}""");
        r.Check(g, "auth.expired reason 可读",
            authExpired.Frame is WsAuthExpiredFrame ae && ae.Payload.Reason == "invalid_token");

        // 四个养成事件 + memory.fact.created
        var pointsChanged = WsFrameParser.Parse(
            """{"type":"points.changed","payload":{"ledgerId":1,"reasonCode":"DAILY_FIRST_CHAT","changeAmount":1,"balanceAfter":10,"balance":10,"relatedItemId":null,"businessDate":"2026-01-01","timestamp":1}}""");
        r.Check(g, "points.changed 字段可读（balanceAfter/balance/businessDate）",
            pointsChanged.Frame is WsPointsChangedFrame pc && pc.Payload.BalanceAfter == 10
            && pc.Payload.ReasonCode == "DAILY_FIRST_CHAT" && pc.Payload.BusinessDate == "2026-01-01");

        var levelChanged = WsFrameParser.Parse(
            """{"type":"level.changed","payload":{"levelCode":"PANDA_LV4","levelName":"黑白骑士","prevLevelCode":"PANDA_LV3","continuousDays":30,"changeType":"UPGRADE","changeSource":"chat","highestLevelCode":"PANDA_LV4","gapDays":0,"breakDeadlineDate":null,"nextLevelCode":"PANDA_LV5","nextLevelName":"功夫大师","daysToNextLevel":30,"timestamp":1}}""");
        r.Check(g, "level.changed 三态 changeType 与进度字段可读",
            levelChanged.Frame is WsLevelChangedFrame lc && lc.Payload.ChangeType == "UPGRADE"
            && lc.Payload.DaysToNextLevel == 30 && lc.Payload.NextLevelName == "功夫大师");

        var streak = WsFrameParser.Parse(
            """{"type":"streak.warning","payload":{"levelCode":"PANDA_LV4","levelName":"黑白骑士","continuousDays":30,"gapDays":3,"remainingDays":2,"deadlineDate":"2026-01-05","timestamp":1}}""");
        r.Check(g, "streak.warning 的 gapDays/remainingDays/deadlineDate 可读",
            streak.Frame is WsStreakWarningFrame sw && sw.Payload.GapDays == 3
            && sw.Payload.RemainingDays == 2 && sw.Payload.DeadlineDate == "2026-01-05");

        var makeup = WsFrameParser.Parse(
            """{"type":"makeup_card.changed","payload":{"reason":"MONTHLY_GRANT","available":2,"used":1,"totalGranted":3,"maxAvailable":12,"lastGrantedMonth":"2026-01","timestamp":1}}""");
        r.Check(g, "makeup_card.changed 的 reason/available 可读",
            makeup.Frame is WsMakeupCardChangedFrame mc && mc.Payload.Reason == "MONTHLY_GRANT"
            && mc.Payload.Available == 2 && mc.Payload.MaxAvailable == 12);

        var fact = WsFrameParser.Parse(
            """{"type":"memory.fact.created","payload":{"factId":"f1","userId":"kris","fact":"喜欢咖啡","timestamp":1}}""");
        r.Check(g, "memory.fact.created 字段可读",
            fact.Frame is WsMemoryFactFrame mf && mf.Payload.FactId == "f1" && mf.Payload.Fact == "喜欢咖啡");

        // points.snapshot 是死事件：保留解析能力但标记不可依赖
        var snapshot = WsFrameParser.Parse("""{"type":"points.snapshot","payload":{"userId":"kris","balance":1,"timestamp":1}}""");
        r.Check(g, "FR-W-PROG-6 points.snapshot 可解析但不作为依赖（仅保留类型）",
            snapshot.Kind == WsFrameParseKind.Known && snapshot.Frame is WsPointsSnapshotFrame);

        r.Check(g, "已知帧 type 全集含 13 项（含 points.snapshot 兜底）",
            WsFrameParser.KnownServerFrameTypes.Count == 13);
    }
}
