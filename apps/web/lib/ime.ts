export type KeyboardCompositionEvent = {
  isComposing?: boolean;
  keyCode?: number;
  nativeEvent?: {
    isComposing?: boolean;
    keyCode?: number;
  };
};

export function isImeComposing(event: KeyboardCompositionEvent): boolean {
  const native = event.nativeEvent;
  return Boolean(
    native?.isComposing ||
    event.isComposing ||
    native?.keyCode === 229 ||
    event.keyCode === 229,
  );
}
