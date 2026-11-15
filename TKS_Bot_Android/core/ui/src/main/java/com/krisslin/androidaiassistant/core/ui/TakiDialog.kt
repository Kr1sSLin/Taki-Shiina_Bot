package com.krisslin.androidaiassistant.core.ui

import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.unit.dp

// 液态玻璃设计稿弹窗：圆角 24 卡片，按钮为左对齐的 accentBg 胶囊
val TakiDialogShape = RoundedCornerShape(24.dp)

@Composable
fun PillButton(text: String, enabled: Boolean = true, onClick: () -> Unit) {
    TextButton(
        onClick = onClick,
        enabled = enabled,
        colors = ButtonDefaults.textButtonColors(containerColor = MaterialTheme.colorScheme.primaryContainer)
    ) { Text(text) }
}
