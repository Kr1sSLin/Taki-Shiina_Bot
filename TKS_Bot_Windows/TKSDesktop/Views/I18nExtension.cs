using System;
using System.Windows.Markup;
using TKSDesktop.App;

namespace TKSDesktop.Views;

/// <summary>XAML 取文案：<c>{local:I18n key}</c>，避免视图内联中文（NFR-W-10）。</summary>
public sealed class I18nExtension(string key) : MarkupExtension
{
    public override object ProvideValue(IServiceProvider serviceProvider) => I18n.T(key);
}
