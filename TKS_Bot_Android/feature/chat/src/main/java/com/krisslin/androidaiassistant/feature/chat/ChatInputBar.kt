package com.krisslin.androidaiassistant.feature.chat

import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsPressedAsState
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.AttachFile
import androidx.compose.material.icons.outlined.SentimentSatisfied
import androidx.compose.material3.Icon
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

private val PillShape = RoundedCornerShape(28.dp)

private val PurpleColor = Color(0xFF7C5CB0)
private val PlaceholderColor = Color(0xFF847A96)
private val IconTintColor = Color(0xFF5D5370)
private val InputTextColor = Color(0xFF1C1726)

/**
 * 沿 45° 对角轴（x + y = 24）严格镜像对称、三角形光学质心精确落在 (12f, 12f) 圆心的纸飞机图标，
 * 含中轴折痕线，彻底消除原旋转矢量图标的重心偏移。
 */
@Composable
internal fun CenteredSendIcon(
    tint: Color,
    modifier: Modifier = Modifier.size(20.dp),
    description: String? = "发送"
) {
    Canvas(
        modifier = if (description != null) {
            modifier.semantics { contentDescription = description }
        } else {
            modifier
        }
    ) {
        val sx = size.width / 24f
        val sy = size.height / 24f
        val strokeWidth = 2.15f * minOf(sx, sy)
        val planePath = Path().apply {
            moveTo(19.2f * sx, 4.8f * sy)
            lineTo(13.6f * sx, 20.8f * sy)
            lineTo(10.2f * sx, 13.8f * sy)
            lineTo(3.2f * sx, 10.4f * sy)
            close()
        }
        drawPath(
            path = planePath,
            color = tint,
            style = Stroke(
                width = strokeWidth,
                cap = StrokeCap.Round,
                join = StrokeJoin.Round
            )
        )
        drawLine(
            color = tint,
            start = Offset(19.2f * sx, 4.8f * sy),
            end = Offset(10.2f * sx, 13.8f * sy),
            strokeWidth = strokeWidth,
            cap = StrokeCap.Round
        )
    }
}

@Composable
fun ChatInputBar(
    bgDark: Boolean,
    bgBitmap: ImageBitmap,
    bgScreenSize: IntSize,
    input: TextFieldValue,
    onInputChange: (TextFieldValue) -> Unit,
    enabled: Boolean,
    canSend: Boolean,
    canAttach: Boolean,
    onSend: () -> Unit,
    onAttachClick: () -> Unit,
    onEmojiClick: () -> Unit,
    modifier: Modifier = Modifier,
    onInputFocused: () -> Unit = {}
) {
    var focused by remember { mutableStateOf(false) }

    val isDark = bgDark
    val focusedBorderBrush = remember(isDark) {
        Brush.linearGradient(
            colors = if (isDark) {
                listOf(Color(0xFFC8BFFA), Color(0xFF9688E8), Color(0xFFA99EF0))
            } else {
                listOf(Color(0xFFA47EE8), Color(0xFF7C5CB0), Color(0xFFB899EE))
            }
        )
    }
    val sendBrush = remember(isDark, canSend) {
        val alpha = if (canSend) 1f else 0.42f
        Brush.linearGradient(
            colors = if (isDark) {
                listOf(Color(0xFFB8AEF6).copy(alpha = alpha), Color(0xFF968AE4).copy(alpha = alpha))
            } else {
                listOf(Color(0xFF8E69CA).copy(alpha = alpha), Color(0xFF6E4DAE).copy(alpha = alpha))
            }
        )
    }
    val inputTextColor = if (isDark) Color(0xFFECEAF6) else InputTextColor
    val placeholderColor = if (isDark) Color(0xFF827DA0) else PlaceholderColor
    val iconTintColor = if (isDark) Color(0xFFB6B2CE) else IconTintColor

    val sendInteraction = remember { MutableInteractionSource() }
    val sendPressed by sendInteraction.collectIsPressedAsState()
    val sendScale by animateFloatAsState(
        targetValue = if (sendPressed) 0.88f else 1f,
        label = "sendScale"
    )

    Box(
        modifier = modifier
            .height(56.dp)
            .graphicsLayer {
                shadowElevation = 10.dp.toPx()
                shape = PillShape
                ambientShadowColor = if (isDark) Color.Black.copy(alpha = 0.36f) else Color(0xFF3E266C).copy(alpha = 0.16f)
                spotShadowColor = if (isDark) Color.Black.copy(alpha = 0.48f) else Color(0xFF3E266C).copy(alpha = 0.24f)
            }
            .clip(PillShape)
    ) {
        LiquidGlassContainer(
            bgDark = bgDark,
            bgBitmap = bgBitmap,
            bgScreenSize = bgScreenSize,
            shape = PillShape,
            borderBrush = if (focused) focusedBorderBrush else null,
            borderWidth = if (focused) 1.35.dp else 1.1.dp,
            modifier = Modifier.matchParentSize()
        ) {
            Row(
                modifier = Modifier
                    .matchParentSize()
                    .padding(horizontal = 8.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                Box(
                    modifier = Modifier
                        .size(40.dp)
                        .clip(CircleShape)
                        .clickable(enabled = enabled, onClick = onEmojiClick),
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        imageVector = Icons.Outlined.SentimentSatisfied,
                        contentDescription = "表情",
                        tint = iconTintColor
                    )
                }

                Spacer(modifier = Modifier.width(4.dp))

                OutlinedTextField(
                    value = input,
                    onValueChange = onInputChange,
                    modifier = Modifier
                        .weight(1f)
                        .onFocusChanged { focusState ->
                            val wasFocused = focused
                            focused = focusState.isFocused
                            if (!wasFocused && focusState.isFocused) {
                                onInputFocused()
                            }
                        },
                    singleLine = false,
                    maxLines = 3,
                    enabled = enabled,
                    textStyle = TextStyle(
                        color = inputTextColor,
                        fontSize = 15.5.sp
                    ),
                    placeholder = {
                        Text(
                            text = "输入消息…",
                            color = placeholderColor,
                            fontSize = 15.5.sp
                        )
                    },
                    colors = OutlinedTextFieldDefaults.colors(
                        focusedContainerColor = Color.Transparent,
                        unfocusedContainerColor = Color.Transparent,
                        focusedBorderColor = Color.Transparent,
                        unfocusedBorderColor = Color.Transparent,
                        disabledContainerColor = Color.Transparent,
                        disabledBorderColor = Color.Transparent,
                        cursorColor = if (isDark) Color(0xFFA99EF0) else PurpleColor,
                        focusedTextColor = inputTextColor,
                        unfocusedTextColor = inputTextColor
                    ),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Text)
                )

                Spacer(modifier = Modifier.width(4.dp))

                Box(
                    modifier = Modifier
                        .size(40.dp)
                        .clip(CircleShape)
                        .clickable(enabled = canAttach, onClick = onAttachClick),
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        imageVector = Icons.Outlined.AttachFile,
                        contentDescription = "附件",
                        tint = iconTintColor
                    )
                }

                Spacer(modifier = Modifier.width(6.dp))

                Box(
                    modifier = Modifier
                        .size(42.dp)
                        .graphicsLayer {
                            scaleX = sendScale
                            scaleY = sendScale
                        }
                        .clip(CircleShape)
                        .background(sendBrush)
                        .border(
                            width = 1.dp,
                            color = Color.White.copy(alpha = if (canSend) 0.42f else 0.14f),
                            shape = CircleShape
                        )
                        .clickable(
                            interactionSource = sendInteraction,
                            indication = null,
                            enabled = canSend,
                            onClick = onSend
                        ),
                    contentAlignment = Alignment.Center
                ) {
                    CenteredSendIcon(
                        tint = if (isDark) Color(0xFF17132C) else Color.White,
                        modifier = Modifier.size(19.dp),
                        description = "发送"
                    )
                }
            }
        }
    }
}
