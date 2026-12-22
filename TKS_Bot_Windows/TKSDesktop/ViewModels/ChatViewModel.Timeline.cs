using CommunityToolkit.Mvvm.Input;
using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Core.Services;

namespace TKSDesktop.ViewModels;

public sealed partial class ChatViewModel
{
    /* ---- 本地搜索 ---- */

    [RelayCommand]
    private void CloseSearch()
    {
        IsSearchOpen = false;
        _searchGeneration++;
        IsSearchBusy = false;
    }

    [RelayCommand]
    private async Task SearchMessagesAsync()
    {
        var term = SearchTerm.Trim();
        var generation = ++_searchGeneration;
        if (term.Length == 0)
        {
            await _dispatcher.InvokeAsync(SearchResults.Clear).ConfigureAwait(true);
            SearchStatusText = I18n.T("chat.search.tooShort");
            return;
        }

        IsSearchBusy = true;
        SearchStatusText = string.Empty;
        try
        {
            var messages = await _chat.SearchAsync(term, 100).ConfigureAwait(true);
            if (generation != _searchGeneration)
            {
                return;
            }

            await _dispatcher.InvokeAsync(() =>
            {
                SearchResults.Clear();
                foreach (var message in messages)
                {
                    SearchResults.Add(ChatSearchResult.From(message, term));
                }
            }).ConfigureAwait(true);
            SearchStatusText = messages.Count == 0
                ? I18n.T("chat.search.noResult")
                : I18n.T("chat.search.count", messages.Count);
        }
        catch
        {
            if (generation == _searchGeneration)
            {
                SearchStatusText = I18n.T("chat.search.failed");
            }
        }
        finally
        {
            if (generation == _searchGeneration)
            {
                IsSearchBusy = false;
            }
        }
    }

    [RelayCommand]
    private async Task JumpToSearchResultAsync(ChatSearchResult? result)
    {
        if (result is null)
        {
            return;
        }

        await LocateMessageAsync(result.MessageId).ConfigureAwait(true);
        CloseSearch();
    }

    /* ---- 生命周期与分页 ---- */

    /// <summary>
    /// 窗口首次显示时调用：首屏本地加载 + 恢复草稿附件 + 刷新未读数。
    /// ⚠️ 不做网络请求（首屏必须是本地数据，FR-W-CHAT-16）。
    /// </summary>
    public async Task InitializeAsync(CancellationToken ct = default)
    {
        await LoadInitialPageAsync(ct).ConfigureAwait(true);
        await RestoreDraftsAsync(ct).ConfigureAwait(true);
        await RefreshUnreadAsync(ct).ConfigureAwait(true);

        if (Messages.Count > 0)
        {
            ScrollToEndRequested?.Invoke(this, EventArgs.Empty);
        }
    }

    /// <summary>向上滚动分页：再取一页更早的消息（页大小 = <see cref="ProtocolConstants.LocalFirstPageSize"/>）。</summary>
    [RelayCommand]
    private async Task LoadMoreAsync()
    {
        if (!CanLoadMore || _loadedCount >= int.MaxValue / 4)
        {
            return;
        }

        var page = await _history
            .ListRecentMessagesAsync(ProtocolConstants.LocalFirstPageSize, _loadedCount)
            .ConfigureAwait(true);

        if (page.Count == 0)
        {
            CanLoadMore = false;
            return;
        }

        await _dispatcher.InvokeAsync(() =>
        {
            // 旧页插到队首，且保持时间升序。
            var index = 0;
            foreach (var view in page)
            {
                RecordSeenWidgetBotMessage(view);
                if (_byId.ContainsKey(view.MessageId))
                {
                    continue;
                }

                var item = new MessageItemViewModel(view);
                _byId[view.MessageId] = item;
                Messages.Insert(index++, item);
            }

            _loadedCount += page.Count;
            RecalculateTimestampVisibility();
        }).ConfigureAwait(true);

        CanLoadMore = page.Count >= ProtocolConstants.LocalFirstPageSize;
    }

    /// <summary>通知可定位到首屏之外的本地消息，分段 Bot 消息定位到第一段。</summary>
    public async Task LocateMessageAsync(string messageId)
    {
        while (!_byId.ContainsKey(messageId) && !_byId.ContainsKey(messageId + "_0") && CanLoadMore)
        {
            var count = Messages.Count;
            await LoadMoreAsync().ConfigureAwait(true);
            if (Messages.Count == count)
            {
                break;
            }
        }

        var target = _byId.ContainsKey(messageId) ? messageId : messageId + "_0";
        if (_byId.ContainsKey(target))
        {
            ScrollToMessageRequested?.Invoke(this, target);
        }
    }

    /// <summary>刷新未读通知数（历史入口红点）。</summary>
    public async Task RefreshUnreadAsync(CancellationToken ct = default)
    {
        var count = await _history.CountUnreadNotificationsAsync(ct).ConfigureAwait(true);
        await _dispatcher.InvokeAsync(() =>
        {
            UnreadNotificationCount = count;
            OnPropertyChanged(nameof(UnreadText));
        }).ConfigureAwait(true);
    }

    /// <summary>把当前 JS 层收集到的未读消息标记为已读（窗口回到前台时 —— FR-W-NOTI-5）。</summary>
    public async Task MarkVisibleIncomingReadAsync(CancellationToken ct = default)
    {
        if (_unreadIncoming.Count == 0)
        {
            return;
        }

        var ids = _unreadIncoming.ToList();
        _unreadIncoming.Clear();
        _ = await _history.MarkNotificationsReadAsync(ids, ct).ConfigureAwait(true);
        await RefreshUnreadAsync(ct).ConfigureAwait(true);
    }

    /* ------------------------------------------------------------------ */
    /* 内部：首屏 / 时间线合并                                            */
    /* ------------------------------------------------------------------ */

    private async Task LoadInitialPageAsync(CancellationToken ct)
    {
        var page = await _history
            .ListRecentMessagesAsync(ProtocolConstants.LocalFirstPageSize, 0, ct)
            .ConfigureAwait(true);

        await _dispatcher.InvokeAsync(() =>
        {
            _byId.Clear();
            Messages.Clear();

            foreach (var view in page)
            {
                RecordSeenWidgetBotMessage(view);
                AppendOrUpdate(view);
            }

            _loadedCount = page.Count;
            CanLoadMore = page.Count >= ProtocolConstants.LocalFirstPageSize;
            RecalculateTimestampVisibility();
        }).ConfigureAwait(true);
    }

    /// <summary>必须在 UI 线程调用（<see cref="Core.Platform.IUiDispatcher"/> 内）。</summary>
    private void AppendOrUpdate(ChatMessageView view)
    {
        if (_byId.TryGetValue(view.MessageId, out var existing))
        {
            existing.Apply(view);
            return;
        }

        var item = new MessageItemViewModel(view);
        _byId[view.MessageId] = item;
        Messages.Add(item);
    }

    /// <summary>
    /// 重算时间显示：同日内、与前一条「非分隔线」消息间隔 ≤ 60 秒时合并（只保留较晚一条的时间）——
    /// FR-W-CHAT-13。跨日由 C-5 分隔线承担，因此跨日永远显示时间。
    /// </summary>
    private void RecalculateTimestampVisibility()
    {
        MessageItemViewModel? previous = null;
        foreach (var item in Messages)
        {
            if (item.IsHistorySeparator)
            {
                item.ShowBotAvatar = false;
                previous = null;
                continue;
            }

            if (previous is null)
            {
                item.ShowTimestamp = true;
            }
            else
            {
                var sameDay = previous.LocalTime.Date == item.LocalTime.Date;
                var deltaSeconds = Math.Abs((item.LocalTime - previous.LocalTime).TotalSeconds);
                item.ShowTimestamp = !(sameDay && deltaSeconds <= 60d);
            }

            item.ShowBotAvatar = item.IsBot && (previous is null || !previous.IsBot || item.ShowTimestamp);
            previous = item;
        }
    }

    /* ------------------------------------------------------------------ */
    /* 内部：服务事件                                                     */
    /* ------------------------------------------------------------------ */

    private void OnConnectionChanged(object? sender, ConnectionSnapshot snapshot)
        => _dispatcher.Invoke(() =>
        {
            ApplyConnection(snapshot);
            ScrollToEndRequested?.Invoke(this, EventArgs.Empty);
        });

    private void OnTypingChanged(object? sender, ChatTypingState state)
        => _dispatcher.Invoke(() => ApplyTyping(state));

    private void OnMessageChanged(object? sender, ChatMessageView view)
    {
        ArgumentNullException.ThrowIfNull(view);

        _dispatcher.Invoke(() =>
        {
            var isNew = !_byId.ContainsKey(view.MessageId);
            AppendOrUpdate(view);

            if (isNew)
            {
                _loadedCount++;

                if (!string.Equals(view.Role, "user", StringComparison.Ordinal))
                {
                    _unreadIncoming.Add(view.MessageId);
                }
            }

            RecalculateTimestampVisibility();
            ScrollToEndRequested?.Invoke(this, EventArgs.Empty);
        });
    }

    private void OnMessageRemoved(object? sender, string messageId)
    {
        if (string.IsNullOrWhiteSpace(messageId))
        {
            return;
        }

        _dispatcher.Invoke(() =>
        {
            if (_byId.Remove(messageId, out var item))
            {
                _ = Messages.Remove(item);
                _loadedCount = Math.Max(0, _loadedCount - 1);
            }

            RecalculateTimestampVisibility();
        });
    }

    private void OnConversationCleared(object? sender, EventArgs e)
    {
        _dispatcher.Invoke(() =>
        {
            _byId.Clear();
            _unreadIncoming.Clear();
            Messages.Clear();
            _loadedCount = 0;
            CanLoadMore = false;
            UnreadNotificationCount = 0;
            OnPropertyChanged(nameof(UnreadText));
            RecalculateTimestampVisibility();
        });
    }

    private void OnNoticeRaised(object? sender, string i18nKey)
    {
        if (string.IsNullOrWhiteSpace(i18nKey))
        {
            return;
        }

        _dispatcher.Invoke(() => ShowNotice(I18n.T(i18nKey)));
    }

    private void OnSyncFailed(object? sender, SyncFailure failure)
        => _dispatcher.Invoke(() => ShowNotice(I18n.T(failure.I18nKey)));

    private void OnChatSynchronized(object? sender, EventArgs e) => _ = MergeSynchronizedHistoryAsync();

    private async Task MergeSynchronizedHistoryAsync()
    {
        try
        {
            var page = await _history.ListRecentMessagesAsync(Math.Max(_loadedCount, ProtocolConstants.LocalFirstPageSize), 0).ConfigureAwait(false);
            await _dispatcher.InvokeAsync(() =>
            {
                foreach (var view in page)
                {
                    RecordSeenWidgetBotMessage(view);
                    AppendOrUpdate(view);
                }

                var sorted = Messages.OrderBy(static item => item.Timestamp).ThenBy(static item => item.MessageId, StringComparer.Ordinal).ToArray();
                for (var i = 0; i < sorted.Length; i++)
                {
                    var oldIndex = Messages.IndexOf(sorted[i]);
                    if (oldIndex != i)
                    {
                        Messages.Move(oldIndex, i);
                    }
                }

                _loadedCount = Messages.Count;
                RecalculateTimestampVisibility();
                CanLoadMore = _loadedCount >= ProtocolConstants.LocalFirstPageSize;
                if (IsFollowingLatest) ScrollToEndRequested?.Invoke(this, EventArgs.Empty);
            }).ConfigureAwait(false);
        }
        catch (Exception)
        {
            _dispatcher.Invoke(() => ShowNotice(I18n.T("error.unknown")));
        }
    }

    private void OnScrollToMessageRequested(object? sender, string messageId)
    {
        if (string.IsNullOrWhiteSpace(messageId))
        {
            return;
        }

        _dispatcher.Invoke(() => ScrollToMessageRequested?.Invoke(this, messageId));
    }

    private void OnProgressChanged(object? sender, ProgressSnapshot snapshot)
        => _dispatcher.Invoke(() => ApplyProgress(snapshot));
}
