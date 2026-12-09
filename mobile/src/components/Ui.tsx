import type { PropsWithChildren, ReactNode } from 'react';
import { useEffect, useRef, useState } from 'react';
import Svg, { Path } from 'react-native-svg';
import { AmbientBackground } from './AmbientBackground';
import {
  ActivityIndicator,
  AccessibilityInfo,
  Animated,
  Pressable,
  SafeAreaView,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  type TextInputProps,
  View,
} from 'react-native';

import { colors, radius, spacing } from '../theme';

export function Screen({
  children,
  scroll = true,
}: PropsWithChildren<{ scroll?: boolean }>) {
  return (
    <SafeAreaView style={styles.safe}>
      <AmbientBackground />
      {scroll ? (
        <ScrollView contentContainerStyle={styles.screen} keyboardShouldPersistTaps="handled">
          {children}
        </ScrollView>
      ) : (
        <View style={styles.screen}>{children}</View>
      )}
    </SafeAreaView>
  );
}

export function Brand() {
  return (
    <View style={styles.brandRow}>
      <Svg width={48} height={48} viewBox="0 0 168 168" accessible={false}><Path fill="#EEF2F7" fillRule="evenodd" d="M16 91V72L40 48H66L84 30H112L138 56V70L152 84V112L130 134H38L16 112ZM36 83V104L46 114H122L132 104V93H118V65L103 50H92L75 68H48Z"/><Path fill="#BDF46A" d="M84 30H112L138 56V70H118V65L103 50H64Z"/></Svg>
      <View>
        <Text style={styles.brand}>CLOUD STORAGE</Text>
        <Text style={styles.brandSubtitle}>личное облако</Text>
      </View>
    </View>
  );
}

export function Title({ children, subtitle }: PropsWithChildren<{ subtitle?: string }>) {
  return (
    <View style={styles.titleBlock}>
      <Text style={styles.title}>{children}</Text>
      {subtitle ? <Text style={styles.subtitle}>{subtitle}</Text> : null}
    </View>
  );
}

export function Card({ children }: PropsWithChildren) {
  return <View style={styles.card}>{children}</View>;
}

export function Field({ label, ...props }: TextInputProps & { label: string }) {
  return (
    <View style={styles.field}>
      <Text style={styles.fieldLabel}>{label}</Text>
      <TextInput
        {...props}
        autoCapitalize={props.autoCapitalize ?? 'none'}
        placeholderTextColor={colors.muted}
        selectionColor="#bdf46a66"
        style={[styles.input, props.multiline && styles.multiline, props.style]}
      />
    </View>
  );
}

export function Button({
  title,
  onPress,
  secondary = false,
  danger = false,
  disabled = false,
  busy = false,
  icon,
}: {
  title: string;
  onPress: () => void;
  secondary?: boolean;
  danger?: boolean;
  disabled?: boolean;
  busy?: boolean;
  icon?: ReactNode;
}) {
  const scale=useRef(new Animated.Value(1)).current;
  const [reduced,setReduced]=useState(true);
  useEffect(()=>{
    let active=true;
    void AccessibilityInfo.isReduceMotionEnabled().then(value=>{if(active)setReduced(value);});
    const subscription=AccessibilityInfo.addEventListener('reduceMotionChanged',setReduced);
    return ()=>{active=false;subscription.remove();};
  },[]);
  const animate=(value:number)=>{if(reduced){scale.setValue(1);return;}Animated.timing(scale,{toValue:value,duration:140,useNativeDriver:true,isInteraction:false}).start();};
  return (
    <Animated.View style={{transform:[{scale}]}}>
    <Pressable
      accessibilityRole="button"
      disabled={disabled || busy}
      onPress={onPress}
      onPressIn={()=>animate(.985)}
      onPressOut={()=>animate(1)}
      style={({ pressed }) => [
        styles.button,
        secondary && styles.secondaryButton,
        danger && styles.dangerButton,
        (disabled || busy) && styles.disabled,
        pressed && styles.pressed,
      ]}
    >
      {busy ? <ActivityIndicator color={!secondary&&!danger?colors.background:colors.white} /> : icon}
      <Text style={[styles.buttonText,!secondary&&!danger&&{color:colors.background}]}>{title}</Text>
    </Pressable>
    </Animated.View>
  );
}

export function Notice({
  children,
  tone = 'blue',
}: PropsWithChildren<{ tone?: 'blue' | 'yellow' | 'red' | 'green' }>) {
  return (
    <View style={[styles.notice, styles[`${tone}Notice`]]}>
      <Text style={styles.noticeText}>{children}</Text>
    </View>
  );
}

export function Empty({ children }: PropsWithChildren) {
  return <Text style={styles.empty}>{children}</Text>;
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: colors.background },
  screen: {
    flexGrow: 1,
    paddingHorizontal: spacing.md,
    paddingTop: spacing.lg,
    paddingBottom: 96,
    gap: spacing.md,
    backgroundColor: 'transparent',
  },
  brandRow: { flexDirection: 'row', alignItems: 'center', gap: spacing.sm, marginBottom: spacing.sm },
  brandMark: {
    width: 48,
    height: 48,
    borderRadius: 13,
    backgroundColor: colors.accent,
    alignItems: 'center',
    justifyContent: 'center',
  },
  brandMarkText: { color: colors.white, fontSize: 18, fontWeight: '900' },
  brand: { color: colors.text, fontWeight: '800', letterSpacing: 1.4, fontSize: 17 },
  brandSubtitle: { color: colors.muted, fontSize: 12 },
  titleBlock: { gap: spacing.xs },
  title: { color: colors.text, fontWeight: '800', fontSize: 30 },
  subtitle: { color: colors.muted, fontSize: 15, lineHeight: 21 },
  card: {
    backgroundColor: colors.surface,
    borderColor: colors.border,
    borderWidth: 1,
    borderRadius: radius.md,
    padding: spacing.md,
    gap: spacing.md,
  },
  field: { gap: spacing.xs },
  fieldLabel: { color: colors.text, fontSize: 13, fontWeight: '700' },
  input: {
    minHeight: 49,
    borderRadius: radius.sm,
    borderWidth: 1,
    borderColor: colors.border,
    backgroundColor: colors.surfaceAlt,
    color: colors.text,
    paddingHorizontal: 14,
    fontSize: 16,
  },
  multiline: { minHeight: 90, paddingTop: 12, textAlignVertical: 'top' },
  button: {
    minHeight: 49,
    borderRadius: radius.sm,
    paddingHorizontal: spacing.md,
    backgroundColor: colors.accent,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: spacing.sm,
  },
  secondaryButton: { backgroundColor: colors.surfaceAlt, borderWidth: 1, borderColor: colors.border },
  dangerButton: { backgroundColor: colors.redDark },
  buttonText: { color: colors.white, fontWeight: '800', fontSize: 15 },
  disabled: { opacity: 0.48 },
  pressed: { opacity: 0.78 },
  notice: { borderRadius: radius.md, borderLeftWidth: 4, padding: spacing.md },
  blueNotice: { backgroundColor: '#131c27', borderLeftColor: colors.blue },
  yellowNotice: { backgroundColor: '#241c12', borderLeftColor: colors.yellow },
  redNotice: { backgroundColor: '#211518', borderLeftColor: colors.red },
  greenNotice: { backgroundColor: '#13221a', borderLeftColor: colors.green },
  noticeText: { color: colors.text, lineHeight: 21 },
  empty: {
    color: colors.muted,
    textAlign: 'center',
    paddingVertical: spacing.xl,
    lineHeight: 22,
  },
});
