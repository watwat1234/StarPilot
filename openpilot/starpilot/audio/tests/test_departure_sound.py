"""Departure chime selection, volume and playback on the Python and native paths."""
import importlib
import shutil
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import numpy as np
import pytest

from openpilot.common.params import Params
from openpilot.selfdrive.ui import soundd
from openpilot.starpilot.audio import departure_sound, sound_pack
from openpilot.starpilot.audio.alert_volume import AUTO
from openpilot.starpilot.audio.departure_alert import ALERT_TYPES
from openpilot.starpilot.audio.departure_sound import AUTO_GAIN, DEPARTURE_SOUND
from openpilot.starpilot.audio.native_playback import NativePlayback

AudibleAlert = soundd.AudibleAlert


class State:
  updated = {'selfdriveState': True}
  logMonoTime: dict[str, int] = {}
  valid = {'selfdriveState': True}
  alive = {'selfdriveState': True}

  def __init__(self, sound, alert_type):
    self.state = NS(alertSound=NS(raw=sound), alertType=alert_type)

  def __getitem__(self, service):
    return self.state


@pytest.fixture
def daemon(tmp_path):
  return soundd.Soundd(Params(str(tmp_path / 'params')), pack_root=tmp_path / 'packs')


def native_gain(daemon):
  commands = []
  native = NativePlayback.__new__(NativePlayback)
  native.owner, native.specs, native.handle = daemon, soundd.sound_list, 1
  native.slots = {key: i for i, key in enumerate(soundd.sound_list)}
  native.critical_alerts = (AudibleAlert.warningSoft, AudibleAlert.warningImmediate)
  native.auto_min = soundd.STARPILOT_AUTO_MIN
  native.sounds = dict(daemon.loaded_sounds)
  native.builtin = {key: daemon.pack_loader.is_builtin(samples) for key, samples in native.sounds.items()}
  native.previous_alert = native.previous_sound = native.last_command = None
  native.restart = native.stop_frame = native.selection_sequence = native.command_sequence = 0
  native.bank_sequence = 1
  vars(native)['lib'] = NS(audio_command=lambda _handle, *command: commands.append(command) or 1)
  native.publish_command()
  return commands[-1]


@pytest.mark.parametrize('alert_type', ALERT_TYPES)
def test_departure_alerts_play_own_chime_once(daemon, alert_type):
  daemon.get_audible_alert(State(AudibleAlert.prompt, alert_type))
  assert daemon.current_alert == daemon.current_sound == DEPARTURE_SOUND
  samples = daemon.loaded_sounds[DEPARTURE_SOUND]
  assert not np.array_equal(samples, daemon.loaded_sounds[AudibleAlert.prompt])
  output = daemon.get_sound_data(len(samples) + 4096)
  assert np.any(output[:len(samples)]) and not np.any(output[len(samples):])
  # The alert text outlasts the chime; it must not replay.
  daemon.get_audible_alert(State(AudibleAlert.prompt, alert_type))
  assert not np.any(daemon.get_sound_data(4096))
  daemon.get_audible_alert(State(AudibleAlert.none, ''))
  assert daemon.current_alert == AudibleAlert.none


@pytest.mark.parametrize('sound,alert_type', [
  (AudibleAlert.prompt, 'laneChangeBlocked/warning'), (AudibleAlert.prompt, ''),
  (AudibleAlert.promptRepeat, ALERT_TYPES[0]),
  (AudibleAlert.warningImmediate, ALERT_TYPES[0]), (AudibleAlert.none, ALERT_TYPES[1])])
def test_other_alerts_are_unchanged(daemon, sound, alert_type):
  daemon.get_audible_alert(State(sound, alert_type))
  assert daemon.current_alert == sound


def test_critical_alert_interrupts_chime(daemon):
  daemon.get_audible_alert(State(AudibleAlert.prompt, ALERT_TYPES[0]))
  daemon.get_sound_data(4096)
  daemon.get_audible_alert(State(AudibleAlert.warningImmediate, 'steerUnavailable/immediateDisable'))
  assert daemon.current_alert == daemon.current_sound == AudibleAlert.warningImmediate
  assert daemon.current_sound_frame == 0


@pytest.mark.parametrize('ambient,saved,expected', [
  (0.1, AUTO, 0.5), (0.6, AUTO, min(1., 0.6 * AUTO_GAIN)), (0.95, AUTO, 1.0), (0.6, 30, 0.3), (0.6, 0, 0.0)])
def test_gain_matches_on_both_paths(daemon, ambient, saved, expected):
  daemon.update_alert(DEPARTURE_SOUND)
  daemon.current_volume = ambient
  daemon.saved_volumes['PromptVolume'] = saved
  command = native_gain(daemon)
  assert command[:3] == (DEPARTURE_SOUND, list(soundd.sound_list).index(DEPARTURE_SOUND), 1)
  assert command[4] == pytest.approx(expected)
  samples = daemon.loaded_sounds[DEPARTURE_SOUND]
  np.testing.assert_allclose(daemon.get_sound_data(len(samples)), samples * expected, atol=1e-6)


@pytest.mark.parametrize('device,ambient_db,base', [('mici', 22, 20), ('tici', 30, 10), ('tizi', 30, 10)])
def test_auto_gain_keeps_the_tuned_loudness(device, ambient_db, base):
  try:
    with patch.object(departure_sound.HARDWARE, 'get_device_type', return_value=device):
      gain = importlib.reload(departure_sound).AUTO_GAIN
  finally:
    importlib.reload(departure_sound)
  for db in (36, 40, 44):
    tuned, current = (base ** ((db - start) / 30 * 0.9 + 0.1 - 1) for start in (30, ambient_db))
    assert gain * current == pytest.approx(2.5 * tuned, rel=0.01)


def test_internal_key_is_safe_for_the_native_mixer():
  assert DEPARTURE_SOUND > 0 and DEPARTURE_SOUND not in AudibleAlert.schema.enumerants.values()
  assert len(soundd.sound_list) <= 16


STOCK_CHIME = Path(soundd.__file__).resolve().parents[1] / 'assets/sounds/departure.wav'
CORRUPT_CHUNK = STOCK_CHIME.read_bytes()[:16] + (0x10000010).to_bytes(4, 'little') + STOCK_CHIME.read_bytes()[20:]


@pytest.mark.parametrize('damaged', [None, b'', b'version https://git-lfs.github.com/spec/v1\n', b'RIFF\x00\x00', CORRUPT_CHUNK],
                         ids=['missing', 'empty', 'lfs_pointer', 'truncated', 'corrupt_chunk'])
def test_bad_chime_file_uses_prompt_and_keeps_critical_alerts(tmp_path, damaged):
  shutil.copytree(Path(soundd.__file__).resolve().parents[1] / 'assets', tmp_path / 'assets',
                  ignore=lambda _path, names: [name for name in names if not name.startswith('sounds') and not name.endswith('.wav')])
  chime = tmp_path / 'assets/sounds/departure.wav'
  chime.unlink()
  if damaged is not None:
    chime.write_bytes(damaged)
  with patch.object(soundd, '__file__', str(tmp_path / 'ui/soundd.py')):
    daemon = soundd.Soundd(Params(str(tmp_path / 'params')), pack_root=tmp_path / 'packs')
  assert daemon.loaded_sounds[DEPARTURE_SOUND] is daemon.loaded_sounds[AudibleAlert.prompt]
  daemon.update_alert(AudibleAlert.warningImmediate)
  assert np.any(daemon.get_sound_data(4096))


def test_unreadable_chime_uses_prompt(tmp_path):
  def read(path):
    if path.name == 'departure.wav':
      raise PermissionError(path)
    return read_wav(path)
  read_wav = sound_pack.read_wav
  with patch.object(sound_pack, 'read_wav', read):
    daemon = soundd.Soundd(Params(str(tmp_path / 'params')), pack_root=tmp_path / 'packs')
  assert daemon.loaded_sounds[DEPARTURE_SOUND] is daemon.loaded_sounds[AudibleAlert.prompt]


def test_only_the_chime_has_a_fallback():
  assert sound_pack.FALLBACK_FILES == {'departure.wav': 'warning.wav'}


@pytest.mark.parametrize('kind', ['valid', 'corrupt', 'absent'])
def test_custom_pack_chime(tmp_path, kind):
  stock = sound_pack.read_wav(STOCK_CHIME)
  pack = tmp_path / 'packs/custom/sounds'
  pack.mkdir(parents=True)
  if kind == 'valid':
    shutil.copyfile(STOCK_CHIME.with_name('engage.wav'), pack / 'departure.wav')
  elif kind == 'corrupt':
    (pack / 'departure.wav').write_bytes(CORRUPT_CHUNK)
  params = Params(str(tmp_path / 'params'))
  params.put('SoundPack', 'custom', block=True)
  daemon = soundd.Soundd(params, pack_root=tmp_path / 'packs')
  expected = sound_pack.read_wav(STOCK_CHIME.with_name('engage.wav')) if kind == 'valid' else stock
  np.testing.assert_array_equal(daemon.loaded_sounds[DEPARTURE_SOUND], expected)
