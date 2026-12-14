using System.Net;
using System.Net.Http;
using System.Text;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;
using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Contracts.Dtos;
using TKSDesktop.Core.Network;
using TKSDesktop.Core.Platform;
using TKSDesktop.Core.Services;
using TKSDesktop.Core.Services.Chat;
using TKSDesktop.Core.Services.Ports;
using TKSDesktop.Core.Services.Sync;
using Xunit;

namespace TKSDesktop.Tests;

public sealed class HistoryImageDownloadTests
{
    [Fact]
    public async Task OriginalBytesSurviveBearerRefreshAndEncodedRequestId()
    {
        var original = new byte[] { 0xff, 0xd8, 0xff, 0xe1, 0x00, 0x0b, 0x45, 0x58, 0x49, 0x46, 0x20, 0x31, 0x32, 0xff, 0xd9 };
        var handler = new ImageHandler(original);
        var tokens = new FakeTokenProvider();
        using var rest = new RestClient(new HttpClient(handler), tokens,
            () => "https://example.test/api/v1/", NullLogger<RestClient>.Instance);

        var result = await rest.GetHistoryImageAsync("source id/1", 0);

        Assert.True(result.IsSuccess);
        Assert.Equal("image/jpeg", result.Value!.MimeType);
        Assert.Equal(original, result.Value.Bytes);
        Assert.Equal(2, handler.Requests.Count);
        Assert.All(handler.Requests, r => Assert.Contains("source%20id%2F1/0", r.Path));
        Assert.Equal("Bearer access-token-old", handler.Requests[0].Authorization);
        Assert.Equal("Bearer access-token-new", handler.Requests[1].Authorization);
        Assert.Equal(1, tokens.RefreshCount);
    }

    [Fact]
    public async Task OversizedOriginalIsRejectedBeforeStorage()
    {
        var handler = new ImageHandler([0xff, 0xd8, 0xff], oversizeHeader: true);
        using var rest = new RestClient(new HttpClient(handler), new FakeTokenProvider(),
            () => "https://example.test/api/v1/", NullLogger<RestClient>.Instance);

        var result = await rest.GetHistoryImageAsync("source", 0);

        Assert.True(result.IsFailure);
        Assert.Equal(ApiFailureKind.InvalidResponse, result.Error!.Kind);
    }

    [Fact]
    public async Task BaseUrlWithoutTrailingSlash_PreservesApiV1Path()
    {
        var original = new byte[] { 0xff, 0xd8, 0xff, 0xd9 };
        var handler = new ImageHandler(original, skipInitialUnauthorized: true);
        using var rest = new RestClient(new HttpClient(handler), new FakeTokenProvider(),
            () => "https://example.test/api/v1", NullLogger<RestClient>.Instance);

        var result = await rest.GetHistoryImageAsync("source", 0);

        Assert.True(result.IsSuccess);
        Assert.Single(handler.Requests);
        Assert.Equal("/api/v1/chat/images/source/0", handler.Requests[0].Path);
    }

    [Fact]
    public async Task SyncService_AssistantRoleMapsToSplitBotMessages_And404ImageDoesNotBlockLatestPages()
    {
        await WithIsolatedRuntimeAsync(async (provider, paths) =>
        {
            var repository = provider.GetRequiredService<IChatRepositoryPort>();
            var checkpoints = Assert.IsAssignableFrom<IHistoryCheckpointPort>(repository);
            var attachments = provider.GetRequiredService<IAttachmentPort>();
            var rest = new SyntheticSyncRest();
            rest.Page = cursor => cursor switch
            {
                "start" => PortCall<ChatHistoryDataDto>.Ok(new()
                {
                    HistorySyncVersion = 1,
                    DatasetGeneration = "gen-1",
                    NextCursor = "page-1",
                    HasMore = true,
                    Items =
                    [
                        new()
                        {
                            MessageId = "old-img-msg",
                            RequestId = "old-img-req",
                            Role = "user",
                            Content = "[图片]",
                            ContentType = "image",
                            ImageCount = 1,
                            Timestamp = 1000,
                            HistorySource = "sql",
                        },
                    ],
                }),
                "page-1" => PortCall<ChatHistoryDataDto>.Ok(new()
                {
                    HistorySyncVersion = 1,
                    DatasetGeneration = "gen-1",
                    NextCursor = "page-2",
                    HasMore = false,
                    Items =
                    [
                        new()
                        {
                            MessageId = "latest-assistant",
                            Role = "assistant",
                            Content = "第一段回复\n第二段回复",
                            ContentType = "text",
                            Timestamp = 2000,
                            HistorySource = "sql",
                        },
                    ],
                }),
                _ => throw new InvalidOperationException("Unexpected cursor " + cursor),
            };
            rest.Image = (_, _) => PortCall<HistoryImageBytes>.Fail("40401", "error.unknown");

            using var sync = new SyncService(
                repository,
                rest,
                provider.GetRequiredService<IUiDispatcher>(),
                NullLogger<SyncService>.Instance,
                attachments: attachments,
                files: provider.GetRequiredService<IFileStoragePort>(),
                paths: paths);

            var failures = new List<SyncFailure>();
            sync.SyncFailed += (_, failure) => failures.Add(failure);

            var written = await sync.SyncFullAsync();

            Assert.True(written >= 3);
            Assert.Empty(failures);
            Assert.Equal("page-2", await checkpoints.GetHistoryStateAsync(rest.HistoryScope));
            Assert.Null(await checkpoints.GetHistoryStateAsync($"{rest.HistoryScope}:image:old-img-msg"));

            var seg0 = await repository.GetMessageAsync("latest-assistant_0");
            var seg1 = await repository.GetMessageAsync("latest-assistant_1");
            Assert.NotNull(seg0);
            Assert.NotNull(seg1);
            Assert.Equal("bot", seg0!.Role);
            Assert.Equal("第一段回复", seg0.Content);
            Assert.Equal("bot", seg1!.Role);
            Assert.Equal("第二段回复", seg1.Content);
            Assert.True(await repository.IsDeliveredAsync("latest-assistant_0"));
            Assert.True(await repository.IsDeliveredAsync("latest-assistant_1"));
        });
    }

    [Fact]
    public async Task DeleteLocalAsync_TombstonesPreventResurrectionOnFullSyncWhileKeepingSiblingSegment()
    {
        await WithIsolatedRuntimeAsync(async (provider, paths) =>
        {
            var repository = provider.GetRequiredService<IChatRepositoryPort>();
            var checkpoints = Assert.IsAssignableFrom<IHistoryCheckpointPort>(repository);
            var attachments = provider.GetRequiredService<IAttachmentPort>();
            var rest = new SyntheticSyncRest();
            var wss = new StubWssPort();

            rest.Page = _ => PortCall<ChatHistoryDataDto>.Ok(new()
            {
                HistorySyncVersion = 1,
                DatasetGeneration = "gen-del",
                NextCursor = "del-done",
                HasMore = false,
                Items =
                [
                    new()
                    {
                        MessageId = "user-to-delete",
                        RequestId = "user-to-delete",
                        Role = "user",
                        Content = "delete me",
                        ContentType = "text",
                        Timestamp = 1000,
                        HistorySource = "sql",
                    },
                    new()
                    {
                        MessageId = "bot-split",
                        Role = "assistant",
                        Content = "first segment\nsecond segment",
                        ContentType = "text",
                        Timestamp = 2000,
                        HistorySource = "sql",
                    },
                ],
                Operations =
                [
                    new()
                    {
                        Status = "failed",
                        RequestIds = ["user-to-delete"],
                        Sources =
                        [
                            new()
                            {
                                MessageId = "user-to-delete",
                                RequestId = "user-to-delete",
                                Role = "user",
                                Content = "delete me",
                                ContentType = "text",
                                Timestamp = 1000,
                            },
                        ],
                    },
                ],
            });

            using var sync = new SyncService(
                repository,
                rest,
                provider.GetRequiredService<IUiDispatcher>(),
                NullLogger<SyncService>.Instance,
                attachments: attachments,
                files: provider.GetRequiredService<IFileStoragePort>(),
                paths: paths);

            using var chat = new ChatService(
                repository,
                wss,
                provider.GetRequiredService<IReminderScheduler>(),
                provider.GetRequiredService<IUserNotificationService>(),
                provider.GetRequiredService<IUiDispatcher>(),
                NullLogger<ChatService>.Instance,
                rest: rest,
                attachmentPort: attachments);

            await sync.SyncFullAsync();
            Assert.NotNull(await repository.GetMessageAsync("user-to-delete"));
            Assert.NotNull(await repository.GetMessageAsync("bot-split_0"));
            Assert.NotNull(await repository.GetMessageAsync("bot-split_1"));

            await repository.UpsertMessageAsync(new ChatMessageRecord(
                "pending_user-to-delete", "bot", "text", "partial", ProtocolConstants.StatusStreaming, 1500));

            var removed = new List<string>();
            chat.MessageRemoved += (_, id) => removed.Add(id);

            await chat.DeleteLocalAsync("user-to-delete");
            await chat.DeleteLocalAsync("bot-split_0");

            Assert.Contains("user-to-delete", removed);
            Assert.Contains("pending_user-to-delete", removed);
            Assert.Contains("bot-split_0", removed);
            Assert.Null(await repository.GetMessageAsync("user-to-delete"));
            Assert.Null(await repository.GetMessageAsync("pending_user-to-delete"));
            Assert.Null(await repository.GetMessageAsync("bot-split_0"));
            Assert.NotNull(await repository.GetMessageAsync("bot-split_1"));
            Assert.Equal("1", await checkpoints.GetHistoryStateAsync($"{rest.HistoryScope}:deleted:user-to-delete"));
            Assert.Equal("1", await checkpoints.GetHistoryStateAsync($"{rest.HistoryScope}:deleted:bot-split_0"));

            await sync.SyncFullAsync();

            Assert.Null(await repository.GetMessageAsync("user-to-delete"));
            Assert.Null(await repository.GetMessageAsync("bot-split_0"));
            var sibling = await repository.GetMessageAsync("bot-split_1");
            Assert.NotNull(sibling);
            Assert.Equal("second segment", sibling!.Content);

            // 删除正在流式生成的占位气泡 pending_{requestId} 后，后续 delta 帧不得复活占位气泡。
            var pendingCreated = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            chat.MessageChanged += (_, message) =>
            {
                if (message.MessageId == "pending_stream-del")
                {
                    pendingCreated.TrySetResult();
                }
            };
            wss.RaiseFrame(new WsReplyStreamFrame("stream-del", new()
            {
                Delta = "partial",
                Done = false,
            }));
            await pendingCreated.Task.WaitAsync(TimeSpan.FromSeconds(5));
            Assert.NotNull(await repository.GetMessageAsync("pending_stream-del"));
            Assert.Equal(1, chat.InFlightStreamCount);

            await chat.DeleteLocalAsync("pending_stream-del");
            Assert.Null(await repository.GetMessageAsync("pending_stream-del"));
            Assert.Equal(0, chat.InFlightStreamCount);

            var probeProcessed = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            chat.TypingChanged += (_, state) =>
            {
                if (state.Stage == "after-deleted-delta")
                {
                    probeProcessed.TrySetResult();
                }
            };
            wss.RaiseFrame(new WsReplyStreamFrame("stream-del", new()
            {
                Delta = " more tokens",
                Done = false,
            }));
            wss.RaiseFrame(new WsTypingFrame(new()
            {
                Typing = true,
                Stage = "after-deleted-delta",
            }));
            await probeProcessed.Task.WaitAsync(TimeSpan.FromSeconds(5));

            Assert.Null(await repository.GetMessageAsync("pending_stream-del"));
            Assert.Equal(0, chat.InFlightStreamCount);
        });
    }

    private static async Task WithIsolatedRuntimeAsync(Func<ServiceProvider, AppPaths, Task> body)
    {
        var root = Path.Combine(Path.GetTempPath(), "tks-hist-test-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        ServiceProvider? provider = null;
        try
        {
            var paths = new AppPaths(root, new Dictionary<string, string?>
            {
                [AppPaths.EnvConfigDir] = Path.Combine(root, "config"),
                [AppPaths.EnvDataDir] = Path.Combine(root, "data"),
                [AppPaths.EnvStateDir] = Path.Combine(root, "state"),
            });
            paths.EnsureDirectories();
            provider = AppBootstrap.BuildServiceProvider(CliOptions.Parse([]), paths);
            await body(provider, paths);
        }
        finally
        {
            if (provider is not null)
            {
                (provider.GetService<Microsoft.Extensions.Logging.ILoggerFactory>() as IDisposable)?.Dispose();
                await provider.DisposeAsync();
            }

            if (Directory.Exists(root))
            {
                Directory.Delete(root, recursive: true);
            }
        }
    }

    private sealed class SyntheticSyncRest : IRestPort, IHistoryCursorPort, IHistoryImagePort
    {
        public string HistoryScope { get; set; } = "synthetic-server:synthetic-owner";
        public Func<string, PortCall<ChatHistoryDataDto>> Page { get; set; } = _ => PortCall<ChatHistoryDataDto>.Ok(new());
        public Func<string, int, PortCall<HistoryImageBytes>> Image { get; set; } = (_, _) => PortCall<HistoryImageBytes>.Fail("404", "error.unknown");

        public Task<PortCall<ChatHistoryDataDto>> GetHistoryCursorPageAsync(string cursor, int limit, CancellationToken cancellationToken = default)
            => Task.FromResult(Page(cursor));

        public Task<PortCall<HistoryImageBytes>> GetHistoryImageAsync(string requestId, int index, CancellationToken cancellationToken = default)
            => Task.FromResult(Image(requestId, index));

        public Task<PortCall<RestChatDataDto>> SendChatAsync(RestChatRequestDto request, CancellationToken cancellationToken = default)
            => Task.FromResult(PortCall<RestChatDataDto>.Fail("NOT_USED", "error.unknown"));

        public Task<PortCall<IReadOnlyList<TimelineItemDto>>> GetChatHistoryAsync(long since, int limit, CancellationToken cancellationToken = default)
            => Task.FromResult(PortCall<IReadOnlyList<TimelineItemDto>>.Ok([]));

        public Task<PortCall<IReadOnlyList<UserFactDto>>> GetMemoryFactsAsync(long since, int limit, CancellationToken cancellationToken = default)
            => Task.FromResult(PortCall<IReadOnlyList<UserFactDto>>.Ok([]));
    }

    private sealed class StubWssPort : IWssPort
    {
        public ConnectionSnapshot Current => new(ConnectionStatus.Connected, 0, null, false);
        public bool IsConnected => true;
        public bool NeedsFullSync => false;
        public event EventHandler<ConnectionSnapshot>? ConnectionChanged { add { } remove { } }
        public event EventHandler<WsServerFrame>? FrameReceived;
        public void RaiseFrame(WsServerFrame frame) => FrameReceived?.Invoke(this, frame);
        public bool SendChatMessage(string requestId, string? content, IReadOnlyList<ChatImagePayloadDto>? images) => true;
        public Task ReconnectAsync(bool manual, CancellationToken cancellationToken = default) => Task.CompletedTask;
        public void MarkFullSyncRequired() { }
    }

    private sealed class ImageHandler(byte[] bytes, bool oversizeHeader = false, bool skipInitialUnauthorized = false) : HttpMessageHandler
    {
        public List<(string Path, string? Authorization)> Requests { get; } = [];

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            Requests.Add((request.RequestUri!.AbsolutePath, request.Headers.Authorization?.ToString()));
            if (!oversizeHeader && !skipInitialUnauthorized && Requests.Count == 1)
            {
                return Task.FromResult(new HttpResponseMessage(HttpStatusCode.Unauthorized)
                {
                    Content = new StringContent("{}", Encoding.UTF8, "application/json"),
                });
            }
            var content = new ByteArrayContent(bytes);
            content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("image/jpeg");
            if (oversizeHeader) content.Headers.ContentLength = ProtocolConstants.MaxImageBytes + 1;
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = content });
        }
    }
}
