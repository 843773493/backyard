import { type IStorageService, StorageScope, StorageTarget } from '../../../upstream/src/vs/platform/storage/common/storage.js';

import type { VoicePreferences } from '../../../../web/src/hooks/composer/voiceMedia.js';
export const voicePreferenceKey = 'backyard.voice.preferences.v1';

export function readVoicePreferences(storage: IStorageService): VoicePreferences {
  return storage.getObject<VoicePreferences>(voicePreferenceKey, StorageScope.PROFILE, {});
}

export function setVoicePreference(storage: IStorageService, key: keyof VoicePreferences, value: string): void {
  const preferences = { ...readVoicePreferences(storage), [key]: value || undefined };
  storage.store(voicePreferenceKey, preferences, StorageScope.PROFILE, StorageTarget.MACHINE);
}
