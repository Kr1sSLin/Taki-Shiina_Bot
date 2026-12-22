package com.krisslin.androidaiassistant.core.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog

// Rev.3 液态玻璃弹窗：圆角 26 悬浮冰晶卡片，菲涅尔渐变描边 + 胶囊按钮
val TakiDialogShape = RoundedCornerShape(26.dp)
private val PillButtonShape = RoundedCornerShape(20.dp)

@Composable
fun PillButton(
    text: String,
    enabled: Boolean = true,
    primary: Boolean = false,
    destructive: Boolean = false,
    onClick: () -> Unit
) {
    val dark = isTakiDarkTheme()
    val bgBrush = when {
        destructive -> Brush.linearGradient(
            if (dark) listOf(Color(0xFFFF7382).copy(alpha = 0.24f), Color(0xFFD64252).copy(alpha = 0.18f))
            else listOf(Color(0xFFD64252).copy(alpha = 0.16f), Color(0xFFF23850).copy(alpha = 0.12f))
        )
        primary -> Brush.linearGradient(
            if (dark) listOf(Color(0xFFB3A8F5), Color(0xFF9386E4))
            else listOf(Color(0xFF8863C4), Color(0xFF6E4CAD))
        )
        else -> Brush.linearGradient(
            if (dark) listOf(Color(0xFFA99EF0).copy(alpha = 0.22f), Color(0xFF7258C2).copy(alpha = 0.16f))
            else listOf(Color(0xFF7C5CB0).copy(alpha = 0.16f), Color(0xFFA47EE8).copy(alpha = 0.12f))
        )
    }
    val textColor = when {
        destructive -> if (dark) Color(0xFFFF7382) else Color(0xFFD64252)
        primary -> if (dark) Color(0xFF17132C) else Color.White
        else -> MaterialTheme.colorScheme.primary
    }
    val rimColor = when {
        destructive -> (if (dark) Color(0xFFFF7382) else Color(0xFFD64252)).copy(alpha = 0.35f)
        primary -> Color.White.copy(alpha = if (dark) 0.35f else 0.48f)
        else -> MaterialTheme.colorScheme.primary.copy(alpha = 0.28f)
    }

    Box(
        modifier = Modifier
            .heightIn(min = 40.dp)
            .alpha(if (enabled) 1f else 0.42f)
            .clip(PillButtonShape)
            .background(bgBrush)
            .border(1.dp, rimColor, PillButtonShape)
            .clickable(enabled = enabled, onClick = onClick)
            .padding(horizontal = 18.dp, vertical = 9.dp),
        contentAlignment = Alignment.Center
    ) {
        Text(
            text = text,
            style = MaterialTheme.typography.labelLarge,
            fontWeight = FontWeight.SemiBold,
            color = textColor
        )
    }
}

@Composable
fun TakiGlassDialog(
    onDismissRequest: () -> Unit,
    title: String,
    actions: @Composable RowScope.() -> Unit,
    content: @Composable ColumnScope.() -> Unit
) {
    Dialog(onDismissRequest = onDismissRequest) {
        ElevatedGlassSurface(
            shape = TakiDialogShape,
            modifier = Modifier.fillMaxWidth()
        ) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(22.dp),
                verticalArrangement = Arrangement.spacedBy(14.dp)
            ) {
                Text(
                    text = title,
                    style = MaterialTheme.typography.titleLarge,
                    fontWeight = FontWeight.Bold,
                    color = MaterialTheme.colorScheme.onSurface
                )
                Column(
                    modifier = Modifier.fillMaxWidth(),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                    content = content
                )
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(10.dp, Alignment.End),
                    verticalAlignment = Alignment.CenterVertically,
                    content = actions
                )
            }
        }
    }
}
