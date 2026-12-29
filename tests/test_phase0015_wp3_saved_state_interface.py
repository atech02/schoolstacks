"""
Phase 0015 (Stage 6 — Step 2A + 2B) — Saved-State Interface
Runtime unit tests for useSaveState and SaveStateIndicator (via existing esbuild + Node.js)
plus integration and read-only regression guards for Profile, School Settings, and SMS Settings.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def _find_node_binary() -> str | None:
    node = shutil.which("node")
    if node:
        return node
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        fnm_root = Path(local_app) / "fnm_multishells"
        if fnm_root.exists():
            for child in fnm_root.iterdir():
                candidate = child / "node.exe"
                if candidate.exists():
                    return str(candidate)
    return None


def test_use_save_state_runtime_all_14_scenarios():
    """
    Compile frontend/src/hooks/useSaveState.ts via existing esbuild and exercise all 14
    required state-machine, concurrency, async-init, error-normalization, and beforeunload
    scenarios at runtime in Node.js (zero new dependencies).
    """
    root = Path(__file__).resolve().parents[1]
    node_bin = _find_node_binary()
    assert node_bin is not None, "Node.js binary is required to run useSaveState runtime tests"

    js_driver = r"""
const assert = require('assert');
const path = require('path');
const esbuild = require(path.resolve('frontend/node_modules/esbuild'));

const out = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/hooks/useSaveState.ts')],
  bundle: true,
  format: 'cjs',
  external: ['react'],
  write: false,
});

// Track window beforeunload listeners
let beforeUnloadListeners = [];
global.window = {
  addEventListener(ev, fn) {
    if (ev === 'beforeunload') beforeUnloadListeners.push(fn);
  },
  removeEventListener(ev, fn) {
    if (ev === 'beforeunload') {
      beforeUnloadListeners = beforeUnloadListeners.filter((f) => f !== fn);
    }
  },
};

function createHookHost(hookFn) {
  let hookIndex = 0;
  const states = [];
  const memos = [];
  const refs = [];
  const effects = [];
  const cleanups = [];
  let pendingEffects = [];

  function depsChanged(prev, next) {
    if (!prev || !next || prev.length !== next.length) return true;
    for (let i = 0; i < next.length; i++) {
      if (!Object.is(prev[i], next[i])) return true;
    }
    return false;
  }

  const fakeReact = {
    useState(initial) {
      const idx = hookIndex++;
      if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial;
      const setState = (val) => {
        states[idx] = typeof val === 'function' ? val(states[idx]) : val;
      };
      return [states[idx], setState];
    },
    useMemo(factory, deps) {
      const idx = hookIndex++;
      if (!memos[idx] || depsChanged(memos[idx].deps, deps)) {
        memos[idx] = { deps, value: factory() };
      }
      return memos[idx].value;
    },
    useCallback(fn, deps) {
      return fakeReact.useMemo(() => fn, deps);
    },
    useRef(initial) {
      const idx = hookIndex++;
      if (!(idx in refs)) refs[idx] = { current: initial };
      return refs[idx];
    },
    useEffect(fn, deps) {
      const idx = hookIndex++;
      if (!effects[idx] || depsChanged(effects[idx].deps, deps)) {
        effects[idx] = { deps };
        pendingEffects.push({ idx, fn });
      }
    },
  };

  const mod = { exports: {} };
  const customRequire = (name) => (name === 'react' ? fakeReact : require(name));
  new Function('exports', 'require', 'module', out.outputFiles[0].text)(mod.exports, customRequire, mod);

  let latest;
  function render(opts) {
    for (let pass = 0; pass < 4; pass++) {
      hookIndex = 0;
      pendingEffects = [];
      latest = mod.exports.useSaveState(opts);
      if (pendingEffects.length === 0) break;
      const run = pendingEffects.slice();
      pendingEffects = [];
      for (const item of run) {
        if (typeof cleanups[item.idx] === 'function') {
          cleanups[item.idx]();
          cleanups[item.idx] = null;
        }
        const cleanupFn = item.fn();
        if (typeof cleanupFn === 'function') {
          cleanups[item.idx] = cleanupFn;
        }
      }
    }
    return latest;
  }

  function unmount() {
    for (let i = 0; i < cleanups.length; i++) {
      if (typeof cleanups[i] === 'function') {
        cleanups[i]();
        cleanups[i] = null;
      }
    }
  }

  return { render, unmount, exports: mod.exports };
}

async function runAll() {
  let deferred = null;
  let saveCalls = 0;
  let nextMode = 'resolve';

  const onSave = (val) => {
    saveCalls++;
    if (nextMode === 'resolve') {
      return Promise.resolve({ ...val });
    }
    if (nextMode === 'api-error') {
      const err = new Error('School name is required');
      err.status = 400;
      return Promise.reject(err);
    }
    if (nextMode === 'network-error') {
      return Promise.reject(new TypeError('Failed to fetch'));
    }
    if (nextMode === 'deferred') {
      return new Promise((resolve, reject) => {
        deferred = { resolve, reject, val };
      });
    }
    return Promise.resolve(val);
  };

  const host = createHookHost();
  const baseOpts = {
    initialValue: { name: '', currency: 'ZMW' },
    onSave,
    enabled: true,
    warnOnUnload: true,
    initialEditing: false,
  };

  // 1 & 10. Initial server values + async syncFromServer -> saved, no false dirty, no beforeunload
  let s = host.render(baseOpts);
  assert.strictEqual(s.status, 'saved');
  assert.strictEqual(s.isDirty, false);
  assert.strictEqual(s.isEditing, false);
  assert.strictEqual(beforeUnloadListeners.length, 0);

  const syncedInit = s.syncFromServer({ name: 'Lusaka High', currency: 'ZMW' });
  assert.strictEqual(syncedInit, true);
  s = host.render(baseOpts);
  assert.strictEqual(s.status, 'saved');
  assert.strictEqual(s.isDirty, false);
  assert.strictEqual(s.draft.name, 'Lusaka High');
  assert.strictEqual(beforeUnloadListeners.length, 0);

  // 2 & 13. Editing changes status to unsaved and attaches beforeunload
  s.enterEditMode();
  s.updateField('name', 'Lusaka Secondary');
  s = host.render(baseOpts);
  assert.strictEqual(s.isEditing, true);
  assert.strictEqual(s.status, 'unsaved');
  assert.strictEqual(s.isDirty, true);
  assert.strictEqual(beforeUnloadListeners.length, 1, 'beforeunload must attach when dirty');

  // 11. Background syncFromServer does NOT silently overwrite active unsaved draft
  const bgSynced = s.syncFromServer({ name: 'Server Background Value', currency: 'USD' });
  assert.strictEqual(bgSynced, false, 'Background sync must not clobber active draft');
  s = host.render(baseOpts);
  assert.strictEqual(s.draft.name, 'Lusaka Secondary');

  // 3 & 14. Reverting back to snapshot restores saved and detaches beforeunload
  s.updateField('name', 'Lusaka High');
  s = host.render(baseOpts);
  assert.strictEqual(s.status, 'saved');
  assert.strictEqual(s.isDirty, false);
  assert.strictEqual(beforeUnloadListeners.length, 0, 'beforeunload must detach when clean');

  // 12. Cancel restores confirmed snapshot and exits edit mode
  s.updateField('name', 'Temporary Edit');
  s = host.render(baseOpts);
  assert.strictEqual(s.status, 'unsaved');
  s.cancelEdit();
  s = host.render(baseOpts);
  assert.strictEqual(s.draft.name, 'Lusaka High');
  assert.strictEqual(s.status, 'saved');
  assert.strictEqual(s.isEditing, false);

  // 4. Successful 2xx save updates snapshot & lastSavedAt
  s.enterEditMode();
  s.updateField('name', 'Lusaka Boys Secondary');
  s = host.render(baseOpts);
  nextMode = 'resolve';
  const okSave = await s.save();
  assert.strictEqual(okSave, true);
  s = host.render(baseOpts);
  assert.strictEqual(s.status, 'saved');
  assert.strictEqual(s.snapshot.name, 'Lusaka Boys Secondary');
  assert(s.lastSavedAt instanceof Date);

  // 5. Failed save preserves draft and shows error
  s.updateField('name', 'Invalid Draft');
  s = host.render(baseOpts);
  nextMode = 'api-error';
  const failSave = await s.save();
  assert.strictEqual(failSave, false);
  s = host.render(baseOpts);
  assert.strictEqual(s.status, 'error');
  assert.strictEqual(s.draft.name, 'Invalid Draft', 'Failed save must preserve draft');
  assert.strictEqual(s.error, 'School name is required');

  // 6. Network failure produces friendly connectivity message
  nextMode = 'network-error';
  await s.save();
  s = host.render(baseOpts);
  assert.strictEqual(s.status, 'error');
  assert(/internet connection|Unable to reach the server/i.test(s.error), 'Friendly network error expected');
  assert.strictEqual(s.draft.name, 'Invalid Draft');

  // 7 & 8. Duplicate concurrent save prevented + edit during in-flight save is NOT overwritten
  s.updateField('name', 'Version A');
  s = host.render(baseOpts);
  nextMode = 'deferred';
  const callsBefore = saveCalls;
  const p1 = s.save();
  s = host.render(baseOpts);
  assert.strictEqual(s.status, 'saving');
  assert.strictEqual(beforeUnloadListeners.length, 1, 'beforeunload active while saving');

  // Attempt duplicate concurrent save -> ignored
  const dup = await s.save();
  assert.strictEqual(dup, false, 'Duplicate concurrent save must be rejected');
  assert.strictEqual(saveCalls, callsBefore + 1);

  // User edits while save is in flight
  s.updateField('name', 'Version B (In-Flight Edit)');
  s = host.render(baseOpts);

  // Resolve in-flight save for Version A -> snapshot becomes Version A, draft stays Version B (unsaved!)
  deferred.resolve({ name: 'Version A', currency: 'ZMW' });
  await p1;
  s = host.render(baseOpts);
  assert.strictEqual(s.snapshot.name, 'Version A');
  assert.strictEqual(s.draft.name, 'Version B (In-Flight Edit)', 'Newer in-flight edit must not be overwritten');
  assert.strictEqual(s.status, 'unsaved', 'Status must remain unsaved after in-flight edit');

  // 9. Stale request response cannot overwrite newer state after resetToSaved
  nextMode = 'deferred';
  const pStale = s.save();
  s = host.render(baseOpts);
  const staleDeferred = deferred;
  s.resetToSaved();
  s = host.render(baseOpts);
  staleDeferred.resolve({ name: 'Stale Value', currency: 'USD' });
  await pStale;
  s = host.render(baseOpts);
  assert.strictEqual(s.snapshot.name, 'Version A', 'Stale response must be ignored');
  assert.strictEqual(s.draft.name, 'Version A');

  // 14 (unmount). beforeunload removed on unmount
  s.updateField('name', 'Dirty Before Unmount');
  s = host.render(baseOpts);
  assert.strictEqual(beforeUnloadListeners.length, 1);
  host.unmount();
  assert.strictEqual(beforeUnloadListeners.length, 0, 'beforeunload must be cleaned up on unmount');

  console.log('USE_SAVE_STATE_RUNTIME_PASSED=14/14');
}

runAll().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", js_driver],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"useSaveState runtime test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "USE_SAVE_STATE_RUNTIME_PASSED=14/14" in proc.stdout


def test_save_state_indicator_runtime_and_accessibility():
    """
    Compile frontend/src/components/ui/SaveStateIndicator.tsx via esbuild and verify
    all 4 states and ARIA live-region attributes at runtime in Node.js.
    """
    root = Path(__file__).resolve().parents[1]
    node_bin = _find_node_binary()
    assert node_bin is not None, "Node.js binary is required"

    js_driver = r"""
const assert = require('assert');
const path = require('path');
const esbuild = require(path.resolve('frontend/node_modules/esbuild'));

const out = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/components/ui/SaveStateIndicator.tsx')],
  bundle: false,
  format: 'cjs',
  write: false,
});

const fakeReact = {
  createElement(type, props, ...children) {
    return { type, props: { ...(props || {}), children } };
  },
  Fragment: Symbol('Fragment'),
};
const fakeJsxRuntime = {
  jsx(type, props, key) {
    return { type, props: { ...(props || {}), ...(key !== undefined ? { key } : {}) } };
  },
  jsxs(type, props, key) {
    return { type, props: { ...(props || {}), ...(key !== undefined ? { key } : {}) } };
  },
  Fragment: fakeReact.Fragment,
};
const mod = { exports: {} };
const customRequire = (name) => {
  if (name === 'react') return fakeReact;
  if (name === 'react/jsx-runtime') return fakeJsxRuntime;
  return require(name);
};
new Function('exports', 'require', 'module', out.outputFiles[0].text)(mod.exports, customRequire, mod);
const { SaveStateIndicator } = mod.exports;

function getText(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(getText).join('');
  if (typeof node === 'object' && node.props && node.props.children) return getText(node.props.children);
  return '';
}

const elSaved = SaveStateIndicator({ status: 'saved' });
assert.strictEqual(elSaved.props.role, 'status');
assert.strictEqual(elSaved.props['aria-live'], 'polite');
assert.strictEqual(elSaved.props['data-save-status'], 'saved');
assert(getText(elSaved).includes('Saved'));

const elUnsaved = SaveStateIndicator({ status: 'unsaved' });
assert.strictEqual(elUnsaved.props.role, 'status');
assert.strictEqual(elUnsaved.props['aria-live'], 'polite');
assert.strictEqual(elUnsaved.props['data-save-status'], 'unsaved');
assert(getText(elUnsaved).includes('Unsaved changes'));

const elSaving = SaveStateIndicator({ status: 'saving' });
assert.strictEqual(elSaving.props.role, 'status');
assert.strictEqual(elSaving.props['aria-live'], 'polite');
assert.strictEqual(elSaving.props['aria-busy'], 'true');
assert.strictEqual(elSaving.props['data-save-status'], 'saving');
assert(getText(elSaving).includes('Saving...'));

const elError = SaveStateIndicator({ status: 'error', error: 'Invalid Sender ID' });
assert.strictEqual(elError.props.role, 'alert');
assert.strictEqual(elError.props['aria-live'], 'assertive');
assert.strictEqual(elError.props['data-save-status'], 'error');
assert(getText(elError).includes('Invalid Sender ID'));

console.log('SAVE_STATE_INDICATOR_PASSED=4/4');
"""
    proc = subprocess.run(
        [node_bin, "-e", js_driver],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"SaveStateIndicator runtime test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "SAVE_STATE_INDICATOR_PASSED=4/4" in proc.stdout


def test_step2b_profile_school_and_sms_settings_integration_and_readonly_preservation():
    """
    Verify Step 2B integrations in UnifiedProfilePanel and AdminPortal,
    confirm Student/Parent profiles remain strictly readOnly, and confirm
    no SMS send calls or boarding optimistic updates were introduced.
    """
    root = Path(__file__).resolve().parents[1]
    profile_tsx = (root / "frontend" / "src" / "components" / "UnifiedProfilePanel.tsx").read_text(encoding="utf-8")
    admin_tsx = (root / "frontend" / "src" / "pages" / "AdminPortal.tsx").read_text(encoding="utf-8")
    student_tsx = (root / "frontend" / "src" / "pages" / "StudentPortal.tsx").read_text(encoding="utf-8")
    parent_tsx = (root / "frontend" / "src" / "pages" / "ParentPortal.tsx").read_text(encoding="utf-8")

    # UnifiedProfilePanel: explicit Edit Profile, Save Changes, Cancel, initialEditing: false, SaveStateIndicator
    assert "useSaveState" in profile_tsx
    assert "initialEditing: false" in profile_tsx
    assert "Edit Profile" in profile_tsx
    assert "SaveStateIndicator" in profile_tsx
    assert "profileSave.cancelEdit" in profile_tsx
    assert "disabled={profileSave.isSaving || !profileSave.isDirty}" in profile_tsx
    assert 'data-testid="readonly-profile-details"' in profile_tsx

    # Student & Parent portals preserve readOnly prop unchanged
    assert "<UnifiedProfilePanel readOnly" in student_tsx
    assert "<UnifiedProfilePanel readOnly" in parent_tsx

    # AdminPortal School Settings, SMS Settings, and Profile tab guards
    assert "const schoolSettingsSave = useSaveState(" in admin_tsx
    assert "const smsSettingsSave = useSaveState" in admin_tsx
    assert "const [profileHasUnsaved, setProfileHasUnsaved] = useState(false);" in admin_tsx
    assert "activeTab === 'profile' && profileHasUnsaved" in admin_tsx
    assert "onUnsavedChange={setProfileHasUnsaved}" in admin_tsx
    assert "exitEditOnCleanSave: true" in profile_tsx
    assert "onUnsavedChange?: (dirtyOrSaving: boolean) => void;" in profile_tsx
    assert "disabled={schoolSettingsSave.isSaving || !schoolSettingsSave.isDirty}" in admin_tsx
    assert "disabled={smsSettingsSave.isSaving || !smsSettingsSave.isDirty}" in admin_tsx
    assert "setBoardingEnabled(confirmedBoarding);" in admin_tsx
    assert "await refreshBootstrap();" in admin_tsx
    assert "handleSelectTab" in admin_tsx
    assert "handleSelectSmsSubTab" in admin_tsx


def test_defects_1_to_4_supersession_edit_exit_unmount_cleansave_date_and_cycles():
    """
    Targeted runtime tests for Audit Findings #1, #2, #3, and #4 against the compiled
    useSaveState.ts module via existing esbuild + Node.js.
    """
    root = Path(__file__).resolve().parents[1]
    node_bin = _find_node_binary()
    assert node_bin is not None, "Node.js binary is required"

    js_driver = r"""
const assert = require('assert');
const path = require('path');
const esbuild = require(path.resolve('frontend/node_modules/esbuild'));

const out = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/hooks/useSaveState.ts')],
  bundle: true,
  format: 'cjs',
  external: ['react'],
  write: false,
});

global.window = {
  addEventListener() {},
  removeEventListener() {},
};

function createHookHost() {
  let hookIndex = 0;
  let stateSetCallsAfterUnmount = 0;
  let unmounted = false;
  const states = [];
  const memos = [];
  const refs = [];
  const effects = [];
  const cleanups = [];
  let pendingEffects = [];

  function depsChanged(prev, next) {
    if (!prev || !next || prev.length !== next.length) return true;
    for (let i = 0; i < next.length; i++) {
      if (!Object.is(prev[i], next[i])) return true;
    }
    return false;
  }

  const fakeReact = {
    useState(initial) {
      const idx = hookIndex++;
      if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial;
      const setState = (val) => {
        if (unmounted) stateSetCallsAfterUnmount++;
        states[idx] = typeof val === 'function' ? val(states[idx]) : val;
      };
      return [states[idx], setState];
    },
    useMemo(factory, deps) {
      const idx = hookIndex++;
      if (!memos[idx] || depsChanged(memos[idx].deps, deps)) {
        memos[idx] = { deps, value: factory() };
      }
      return memos[idx].value;
    },
    useCallback(fn, deps) {
      return fakeReact.useMemo(() => fn, deps);
    },
    useRef(initial) {
      const idx = hookIndex++;
      if (!(idx in refs)) refs[idx] = { current: initial };
      return refs[idx];
    },
    useEffect(fn, deps) {
      const idx = hookIndex++;
      if (!effects[idx] || depsChanged(effects[idx].deps, deps)) {
        effects[idx] = { deps };
        pendingEffects.push({ idx, fn });
      }
    },
  };

  const mod = { exports: {} };
  const customRequire = (name) => (name === 'react' ? fakeReact : require(name));
  new Function('exports', 'require', 'module', out.outputFiles[0].text)(mod.exports, customRequire, mod);

  let latest;
  function render(opts) {
    for (let pass = 0; pass < 4; pass++) {
      hookIndex = 0;
      pendingEffects = [];
      latest = mod.exports.useSaveState(opts);
      if (pendingEffects.length === 0) break;
      const run = pendingEffects.slice();
      pendingEffects = [];
      for (const item of run) {
        if (typeof cleanups[item.idx] === 'function') {
          cleanups[item.idx]();
          cleanups[item.idx] = null;
        }
        const cleanupFn = item.fn();
        if (typeof cleanupFn === 'function') cleanups[item.idx] = cleanupFn;
      }
    }
    return latest;
  }

  function unmount() {
    unmounted = true;
    for (let i = 0; i < cleanups.length; i++) {
      if (typeof cleanups[i] === 'function') {
        cleanups[i]();
        cleanups[i] = null;
      }
    }
  }

  return {
    render,
    unmount,
    exports: mod.exports,
    getStateSetCallsAfterUnmount: () => stateSetCallsAfterUnmount,
  };
}

async function runAll() {
  // ── DEFECT #1: Reset & forced syncFromServer during in-flight save ──
  let deferred = null;
  let saveCalls = 0;
  let mode = 'deferred';
  const onSave = (val) => {
    saveCalls++;
    if (mode === 'resolve') return Promise.resolve({ ...val });
    if (mode === 'reject') return Promise.reject(new Error('Validation failed'));
    return new Promise((resolve, reject) => {
      deferred = { resolve, reject };
    });
  };

  const h1 = createHookHost();
  const opts1 = {
    initialValue: { name: 'Alpha' },
    onSave,
    initialEditing: false,
    exitEditOnCleanSave: true,
  };
  let s = h1.render(opts1);

  // Defect #4 (Clean-save guard): save() when clean must return false without calling onSave
  const cleanSave = await s.save();
  assert.strictEqual(cleanSave, false, 'Clean save must be rejected');
  assert.strictEqual(saveCalls, 0, 'onSave must not be called when clean');

  // 1a. Reset during in-flight save + late resolution -> not stuck in saving + next save succeeds
  s.enterEditMode();
  s.updateField('name', 'Beta');
  s = h1.render(opts1);
  const p1 = s.save();
  s = h1.render(opts1);
  assert.strictEqual(s.status, 'saving');
  const d1 = deferred;
  s.resetToSaved();
  s = h1.render(opts1);
  assert.strictEqual(s.status, 'saved', 'resetToSaved must immediately clear saving status');
  assert.strictEqual(s.isSaving, false);
  d1.resolve({ name: 'Stale Beta' });
  await p1;
  s = h1.render(opts1);
  assert.strictEqual(s.status, 'saved');
  assert.strictEqual(s.snapshot.name, 'Alpha');

  // Subsequent save after reset must work
  s.updateField('name', 'Gamma');
  s = h1.render(opts1);
  mode = 'resolve';
  assert.strictEqual(await s.save(), true, 'Subsequent save after reset must succeed');
  s = h1.render(opts1);
  assert.strictEqual(s.snapshot.name, 'Gamma');
  // Defect #2: exitEditOnCleanSave exits edit mode on clean 2xx save!
  assert.strictEqual(s.isEditing, false, 'Clean 2xx save must exit edit mode');

  // 1b. Reset during in-flight save + late rejection -> ignored, no error, next save works
  s.enterEditMode();
  s.updateField('name', 'Delta');
  s = h1.render(opts1);
  mode = 'deferred';
  const p2 = s.save();
  s = h1.render(opts1);
  const d2 = deferred;
  s.resetToSaved();
  s = h1.render(opts1);
  assert.strictEqual(s.status, 'saved');
  d2.reject(new Error('Late failure'));
  await p2;
  s = h1.render(opts1);
  assert.strictEqual(s.status, 'saved', 'Late rejection after reset must not set error');
  assert.strictEqual(s.error, null);

  // 1c. Forced syncFromServer during in-flight save -> immediately clears saving, ignores stale response, next save works
  s.updateField('name', 'Epsilon');
  s = h1.render(opts1);
  mode = 'deferred';
  const p3 = s.save();
  s = h1.render(opts1);
  const d3 = deferred;
  const forcedOk = s.syncFromServer({ name: 'ServerFresh' }, { force: true });
  assert.strictEqual(forcedOk, true);
  s = h1.render(opts1);
  assert.strictEqual(s.status, 'saved');
  assert.strictEqual(s.isSaving, false);
  assert.strictEqual(s.draft.name, 'ServerFresh');
  d3.resolve({ name: 'Stale Epsilon' });
  await p3;
  s = h1.render(opts1);
  assert.strictEqual(s.snapshot.name, 'ServerFresh');
  s.updateField('name', 'Zeta');
  s = h1.render(opts1);
  mode = 'resolve';
  assert.strictEqual(await s.save(), true, 'Subsequent save after forced sync must succeed');

  // ── DEFECT #2: Newer edit during in-flight save stays in edit mode; failed save stays in edit mode ──
  s = h1.render(opts1);
  s.enterEditMode();
  s.updateField('name', 'Edit1');
  s = h1.render(opts1);
  mode = 'deferred';
  const p4 = s.save();
  s = h1.render(opts1);
  const d4 = deferred;
  s.updateField('name', 'Edit2 During Flight');
  s = h1.render(opts1);
  d4.resolve({ name: 'Edit1' });
  await p4;
  s = h1.render(opts1);
  assert.strictEqual(s.isEditing, true, 'Must remain in edit mode when newer edits occurred during save');
  assert.strictEqual(s.status, 'unsaved');
  assert.strictEqual(s.draft.name, 'Edit2 During Flight');

  // Failed save preserves draft and edit mode
  mode = 'reject';
  assert.strictEqual(await s.save(), false);
  s = h1.render(opts1);
  assert.strictEqual(s.isEditing, true, 'Failed save must remain in edit mode');
  assert.strictEqual(s.status, 'error');
  assert.strictEqual(s.draft.name, 'Edit2 During Flight');

  // ── DEFECT #4a: Unmount during in-flight save produces ZERO post-unmount setState calls ──
  const hUnmount = createHookHost();
  let unmountDeferred = null;
  const optsU = {
    initialValue: { name: 'Start' },
    onSave: () => new Promise((res, rej) => { unmountDeferred = { res, rej }; }),
  };
  let su = hUnmount.render(optsU);
  su.updateField('name', 'Changed');
  su = hUnmount.render(optsU);
  const pu = su.save();
  su = hUnmount.render(optsU);
  assert.strictEqual(su.status, 'saving');
  hUnmount.unmount();
  unmountDeferred.res({ name: 'Changed' });
  await pu;
  assert.strictEqual(hUnmount.getStateSetCallsAfterUnmount(), 0, 'No setState allowed after unmount');

  // ── DEFECT #4b: Date serialization (valid & invalid) + Cyclic reference detection ──
  const { stableSerialize } = h1.exports;
  const dJan = new Date('2026-01-01T00:00:00.000Z');
  const dJun = new Date('2026-06-01T00:00:00.000Z');
  const dInv1 = new Date('not-a-date');
  const dInv2 = new Date(NaN);
  assert.notStrictEqual(stableSerialize({ dob: dJan }), stableSerialize({ dob: dJun }), 'Distinct Dates must not collide');
  assert.strictEqual(stableSerialize({ dob: dJan }), stableSerialize({ dob: new Date('2026-01-01T00:00:00.000Z') }));
  assert.strictEqual(stableSerialize({ dob: dInv1 }), stableSerialize({ dob: dInv2 }));
  assert(stableSerialize({ dob: dInv1 }).includes('Date(Invalid)'));

  const cyclic = { a: 1 };
  cyclic.self = cyclic;
  assert.throws(() => stableSerialize(cyclic), /Circular reference/i, 'Cyclic object must throw clear TypeError');

  console.log('DEFECTS_1_TO_4_RUNTIME_PASSED=ALL');
}

runAll().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", js_driver],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Defect #1-#4 runtime test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "DEFECTS_1_TO_4_RUNTIME_PASSED=ALL" in proc.stdout


def test_step2c_runtime_allow_clean_attendance_marks_and_staff_roll_call():
    """
    Stage 6 Step 2C runtime tests (esbuild + Node.js) covering:
    1. save({ allowClean: true }) vs default clean-save guard and shared concurrency lock.
    2. Teacher Attendance unrecorded all-Present first submission, Edit/Cancel, and 409 force-sync.
    3. Teacher Marks HTTP 400 draft preservation and clean draft promotion to Submit for Approval.
    4. Staff Roll Call daily batch dirty tracking, Cancel reset, and duplicate-save blocking.
    """
    root = Path(__file__).resolve().parents[1]
    node_bin = _find_node_binary()
    assert node_bin is not None, "Node.js binary is required"

    js_driver = r"""
const assert = require('assert');
const path = require('path');
const esbuild = require(path.resolve('frontend/node_modules/esbuild'));

const out = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/hooks/useSaveState.ts')],
  bundle: true,
  format: 'cjs',
  external: ['react'],
  write: false,
});

global.window = { addEventListener() {}, removeEventListener() {} };

function createHookHost() {
  let hookIndex = 0;
  const states = [];
  const memos = [];
  const refs = [];
  const effects = [];
  const cleanups = [];
  let pendingEffects = [];

  function depsChanged(prev, next) {
    if (!prev || !next || prev.length !== next.length) return true;
    for (let i = 0; i < next.length; i++) {
      if (!Object.is(prev[i], next[i])) return true;
    }
    return false;
  }

  const fakeReact = {
    useState(initial) {
      const idx = hookIndex++;
      if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial;
      const setState = (val) => {
        states[idx] = typeof val === 'function' ? val(states[idx]) : val;
      };
      return [states[idx], setState];
    },
    useMemo(factory, deps) {
      const idx = hookIndex++;
      if (!memos[idx] || depsChanged(memos[idx].deps, deps)) {
        memos[idx] = { deps, value: factory() };
      }
      return memos[idx].value;
    },
    useCallback(fn, deps) {
      return fakeReact.useMemo(() => fn, deps);
    },
    useRef(initial) {
      const idx = hookIndex++;
      if (!(idx in refs)) refs[idx] = { current: initial };
      return refs[idx];
    },
    useEffect(fn, deps) {
      const idx = hookIndex++;
      if (!effects[idx] || depsChanged(effects[idx].deps, deps)) {
        effects[idx] = { deps };
        pendingEffects.push({ idx, fn });
      }
    },
  };

  const mod = { exports: {} };
  const customRequire = (name) => (name === 'react' ? fakeReact : require(name));
  new Function('exports', 'require', 'module', out.outputFiles[0].text)(mod.exports, customRequire, mod);

  let latest;
  function render(opts) {
    for (let pass = 0; pass < 4; pass++) {
      hookIndex = 0;
      pendingEffects = [];
      latest = mod.exports.useSaveState(opts);
      if (pendingEffects.length === 0) break;
      const run = pendingEffects.slice();
      pendingEffects = [];
      for (const item of run) {
        if (typeof cleanups[item.idx] === 'function') {
          cleanups[item.idx]();
          cleanups[item.idx] = null;
        }
        const cleanupFn = item.fn();
        if (typeof cleanupFn === 'function') cleanups[item.idx] = cleanupFn;
      }
    }
    return latest;
  }

  return { render };
}

async function runAll() {
  // ── 1. Teacher Attendance: unrecorded all-Present starts dirty, submits, exits edit, 409 force-sync ──
  const attHost = createHookHost();
  let attCalls = 0;
  let attMode = 'resolve';
  let attDeferred = null;
  const attOpts = {
    initialValue: { recorded: false, records: {}, remarks: {} },
    enabled: true,
    warnOnUnload: true,
    initialEditing: false,
    exitEditOnCleanSave: true,
    onSave: async (submitted) => {
      attCalls++;
      if (attMode === '409') {
        const err = new Error('Daily attendance already saved.');
        err.status = 409;
        err.code = 'ATTENDANCE_ALREADY_SAVED';
        throw err;
      }
      if (attMode === 'deferred') {
        return new Promise((resolve, reject) => {
          attDeferred = { resolve, reject };
        });
      }
      return { recorded: true, records: submitted.records, remarks: submitted.remarks };
    },
  };

  let att = attHost.render(attOpts);
  att.syncFromServer({ recorded: false, records: {}, remarks: {} }, { force: true });
  att.setDraft({
    recorded: true,
    records: { 101: 'Present', 102: 'Present' },
    remarks: { 101: '', 102: '' },
  });
  att.enterEditMode();
  att = attHost.render(attOpts);
  assert.strictEqual(att.isDirty, true, 'Unrecorded all-Present sheet must start dirty');
  assert.strictEqual(att.status, 'unsaved');
  assert.strictEqual(att.isEditing, true);

  // First submission succeeds, becomes saved, exits edit mode
  const attOk = await att.save();
  assert.strictEqual(attOk, true);
  assert.strictEqual(attCalls, 1);
  att = attHost.render(attOpts);
  assert.strictEqual(att.status, 'saved');
  assert.strictEqual(att.isDirty, false);
  assert.strictEqual(att.isEditing, false);

  // Edit & Cancel restores confirmed snapshot
  att.enterEditMode();
  att.setDraft((prev) => ({ ...prev, records: { ...prev.records, 102: 'Absent' } }));
  att = attHost.render(attOpts);
  assert.strictEqual(att.status, 'unsaved');
  att.cancelEdit();
  att = attHost.render(attOpts);
  assert.strictEqual(att.draft.records[102], 'Present');
  assert.strictEqual(att.isEditing, false);
  assert.strictEqual(att.status, 'saved');

  // 409 conflict force-sync recovers cleanly without getting stuck in saving
  att.enterEditMode();
  att.setDraft((prev) => ({ ...prev, records: { ...prev.records, 101: 'Late' } }));
  att = attHost.render(attOpts);
  attMode = 'deferred';
  const pConflict = att.save();
  att = attHost.render(attOpts);
  assert.strictEqual(att.status, 'saving');
  att.syncFromServer(
    { recorded: true, records: { 101: 'Present', 102: 'Present' }, remarks: { 101: 'Server', 102: '' } },
    { force: true }
  );
  att.exitEditMode();
  attDeferred.reject(new Error('409 Conflict'));
  await pConflict;
  att = attHost.render(attOpts);
  assert.strictEqual(att.status, 'saved');
  assert.strictEqual(att.isSaving, false);
  assert.strictEqual(att.isEditing, false);
  assert.strictEqual(att.draft.remarks[101], 'Server');

  // ── 2. Teacher Marks: 400 preserves draft; save({ allowClean: true }) promotes clean draft & shares lock ──
  const resHost = createHookHost();
  let resCalls = 0;
  let resMode = '400';
  let resDeferred = null;
  let lastAction = 'save_draft';
  const resOpts = {
    initialValue: { marks: {}, remarks: {} },
    enabled: true,
    warnOnUnload: true,
    initialEditing: false,
    exitEditOnCleanSave: true,
    onSave: async (submitted) => {
      resCalls++;
      if (resMode === '400') {
        const err = new Error('Score must be between 0 and 100.');
        err.status = 400;
        throw err;
      }
      if (resMode === 'deferred') {
        return new Promise((resolve, reject) => {
          resDeferred = { resolve, reject, action: lastAction, submitted };
        });
      }
      return submitted;
    },
  };

  let res = resHost.render(resOpts);
  res.syncFromServer({ marks: { 1: '' }, remarks: { 1: '' } }, { force: true });
  res.enterEditMode();
  res.setDraft({ marks: { 1: '150' }, remarks: { 1: 'Typo' } });
  res = resHost.render(resOpts);
  assert.strictEqual(await res.save(), false, 'HTTP 400 must fail save');
  res = resHost.render(resOpts);
  assert.strictEqual(res.status, 'error');
  assert.strictEqual(res.draft.marks[1], '150', 'HTTP 400 must preserve unsaved marks draft');
  assert.strictEqual(res.isEditing, true);

  // Fix score and save as draft -> clean saved state
  res.setDraft({ marks: { 1: '88' }, remarks: { 1: 'Good' } });
  res = resHost.render(resOpts);
  resMode = 'resolve';
  assert.strictEqual(await res.save(), true);
  res = resHost.render(resOpts);
  assert.strictEqual(res.status, 'saved');
  assert.strictEqual(res.isDirty, false);
  assert.strictEqual(res.isEditing, false);

  // Default save() on clean draft is skipped
  const callsBeforeClean = resCalls;
  assert.strictEqual(await res.save(), false, 'Default save() on clean draft must be no-op');
  assert.strictEqual(resCalls, callsBeforeClean);

  // save({ allowClean: true }) promotes clean draft & shares single in-flight lock
  resMode = 'deferred';
  lastAction = 'submit_for_approval';
  const pPromote = res.save({ allowClean: true });
  res = resHost.render(resOpts);
  assert.strictEqual(res.status, 'saving');
  assert.strictEqual(resCalls, callsBeforeClean + 1);

  // Concurrent save or clean-promote while in flight must be blocked
  assert.strictEqual(await res.save({ allowClean: true }), false, 'Concurrent allowClean save must be blocked');
  assert.strictEqual(await res.save(), false, 'Concurrent normal save must be blocked');
  assert.strictEqual(resCalls, callsBeforeClean + 1);

  resDeferred.resolve(resDeferred.submitted);
  assert.strictEqual(await pPromote, true);
  res = resHost.render(resOpts);
  assert.strictEqual(res.status, 'saved');
  assert.strictEqual(res.isSaving, false);

  // ── 3. Staff Roll Call: dirty tracking, Cancel reset, concurrent save block ──
  const staffHost = createHookHost();
  let staffCalls = 0;
  let staffDeferred = null;
  const staffOpts = {
    initialValue: {},
    enabled: true,
    warnOnUnload: true,
    onSave: async (submitted) => {
      staffCalls++;
      return new Promise((resolve) => {
        staffDeferred = { resolve, submitted };
      });
    },
  };
  let staff = staffHost.render(staffOpts);
  staff.syncFromServer({ 10: { status: '', arrival_time: '', remarks: '' } }, { force: true });
  staff = staffHost.render(staffOpts);
  assert.strictEqual(staff.isDirty, false);

  staff.setDraft({ 10: { status: 'Present', arrival_time: '07:45', remarks: 'On time' } });
  staff = staffHost.render(staffOpts);
  assert.strictEqual(staff.isDirty, true);
  assert.strictEqual(staff.status, 'unsaved');

  // Cancel restores clean snapshot
  staff.resetToSaved();
  staff = staffHost.render(staffOpts);
  assert.strictEqual(staff.isDirty, false);
  assert.strictEqual(staff.draft[10].status, '');

  // Mark again and save with concurrent duplicate click blocked
  staff.setDraft({ 10: { status: 'Late', arrival_time: '08:15', remarks: 'Traffic' } });
  staff = staffHost.render(staffOpts);
  const pStaff = staff.save();
  staff = staffHost.render(staffOpts);
  assert.strictEqual(staff.status, 'saving');
  assert.strictEqual(await staff.save(), false, 'Duplicate staff roll call save must be blocked');
  assert.strictEqual(staffCalls, 1);
  staffDeferred.resolve(staffDeferred.submitted);
  assert.strictEqual(await pStaff, true);
  staff = staffHost.render(staffOpts);
  assert.strictEqual(staff.status, 'saved');
  assert.strictEqual(staff.isDirty, false);

  console.log('STEP2C_RUNTIME_PASSED=ALL');
}

runAll().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", js_driver],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Step 2C runtime test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "STEP2C_RUNTIME_PASSED=ALL" in proc.stdout


def test_step2c_teacher_attendance_marks_and_staff_roll_call_integration_guards():
    """
    Verify Stage 6 Step 2C wiring across TeacherPortal.tsx, StaffRollCallPanel.tsx,
    and AdminPortal.tsx while preserving read-only profile and WP7/self-marking guards.
    """
    root = Path(__file__).resolve().parents[1]
    teacher_tsx = (root / "frontend" / "src" / "pages" / "TeacherPortal.tsx").read_text(encoding="utf-8")
    staff_tsx = (root / "frontend" / "src" / "components" / "StaffRollCallPanel.tsx").read_text(encoding="utf-8")
    admin_tsx = (root / "frontend" / "src" / "pages" / "AdminPortal.tsx").read_text(encoding="utf-8")

    # WP-2C-1 & WP-2C-2: TeacherPortal Attendance + Marks saved-state & guards
    assert "const attSave = useSaveState<TeacherAttendanceDraft>(" in teacher_tsx
    assert "const resultsSave = useSaveState<TeacherResultsDraft>(" in teacher_tsx
    assert "confirmDiscardAttendance" in teacher_tsx
    assert "confirmDiscardResults" in teacher_tsx
    assert "onSelectTab={handleSelectTab}" in teacher_tsx
    assert "ATTENDANCE_ALREADY_SAVED" in teacher_tsx
    assert "resultsSave.save({ allowClean })" in teacher_tsx
    assert "SaveStateIndicator" in teacher_tsx
    assert "canMarkSelectedDate" in teacher_tsx
    assert "resultsLocked" in teacher_tsx
    assert "<UnifiedProfilePanel readOnly" in teacher_tsx

    # WP-2C-3: StaffRollCallPanel saved-state, guards, secondary locks, self-marking preserved
    assert "onUnsavedChange?: (hasUnsaved: boolean) => void;" in staff_tsx
    assert "const rollCallSave = useSaveState<StaffRollCallDraftMap>(" in staff_tsx
    assert "handleChangeAttDate" in staff_tsx
    assert "handleSelectSubTab" in staff_tsx
    assert "SaveStateIndicator" in staff_tsx
    assert "corrSaving" in staff_tsx
    assert "staffSaving" in staff_tsx
    assert "if (row.is_self || row.record) continue;" in staff_tsx
    assert "Mandatory Reason for Correction" in staff_tsx

    # AdminPortal tab guard wired to StaffRollCallPanel
    assert "const [staffRollCallHasUnsaved, setStaffRollCallHasUnsaved] = useState(false);" in admin_tsx
    assert "onUnsavedChange={setStaffRollCallHasUnsaved}" in admin_tsx
    assert "activeTab === 'staff-roll-call' && staffRollCallHasUnsaved" in admin_tsx


def test_step2c_polish_runtime_attendance_409_and_marks_unlock_transition():
    """
    Stage 6 Step 2C Polish runtime tests (esbuild + Node.js) executing the REAL
    TeacherPortal.tsx exported helpers alongside the REAL useSaveState.ts:
    1. Attendance HTTP 409 conflict notification survives server refresh, replaces
       stale draft, blocks re-saving stale draft, and ordinary loads still clear errors.
    2. Marks unlock transition (submitted/published -> unrecorded) enters edit mode
       after the unlocked render makes enabled=true, while locked/draft/empty loads stay non-editing.
    """
    root = Path(__file__).resolve().parents[1]
    node_bin = _find_node_binary()
    assert node_bin is not None, "Node.js binary is required"

    js_driver = r"""
const assert = require('assert');
const path = require('path');
const esbuild = require(path.resolve('frontend/node_modules/esbuild'));

// Compile real useSaveState.ts
const hookOut = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/hooks/useSaveState.ts')],
  bundle: true,
  format: 'cjs',
  external: ['react'],
  write: false,
});

// Compile real TeacherPortal.tsx (transpile only; mock sibling imports to execute exported helpers directly)
const portalOut = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/pages/TeacherPortal.tsx')],
  bundle: false,
  format: 'cjs',
  write: false,
});

global.window = { addEventListener() {}, removeEventListener() {} };

const noop = () => null;
const dummyProxy = new Proxy({}, { get: () => noop });
const portalMod = { exports: {} };
const portalRequire = (name) => {
  if (name === 'react' || name === 'react/jsx-runtime') return dummyProxy;
  return dummyProxy;
};
new Function('exports', 'require', 'module', portalOut.outputFiles[0].text)(
  portalMod.exports,
  portalRequire,
  portalMod
);

const {
  isAttendanceAlreadySavedConflict,
  handleAttendanceAlreadySavedConflict,
  shouldAutoEnterResultsEditMode,
} = portalMod.exports;

assert.strictEqual(typeof isAttendanceAlreadySavedConflict, 'function');
assert.strictEqual(typeof handleAttendanceAlreadySavedConflict, 'function');
assert.strictEqual(typeof shouldAutoEnterResultsEditMode, 'function');

function createHookHost() {
  let hookIndex = 0;
  const states = [];
  const memos = [];
  const refs = [];
  const effects = [];
  const cleanups = [];
  let pendingEffects = [];

  function depsChanged(prev, next) {
    if (!prev || !next || prev.length !== next.length) return true;
    for (let i = 0; i < next.length; i++) {
      if (!Object.is(prev[i], next[i])) return true;
    }
    return false;
  }

  const fakeReact = {
    useState(initial) {
      const idx = hookIndex++;
      if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial;
      const setState = (val) => {
        states[idx] = typeof val === 'function' ? val(states[idx]) : val;
      };
      return [states[idx], setState];
    },
    useMemo(factory, deps) {
      const idx = hookIndex++;
      if (!memos[idx] || depsChanged(memos[idx].deps, deps)) {
        memos[idx] = { deps, value: factory() };
      }
      return memos[idx].value;
    },
    useCallback(fn, deps) {
      return fakeReact.useMemo(() => fn, deps);
    },
    useRef(initial) {
      const idx = hookIndex++;
      if (!(idx in refs)) refs[idx] = { current: initial };
      return refs[idx];
    },
    useEffect(fn, deps) {
      const idx = hookIndex++;
      if (!effects[idx] || depsChanged(effects[idx].deps, deps)) {
        effects[idx] = { deps };
        pendingEffects.push({ idx, fn });
      }
    },
  };

  const mod = { exports: {} };
  const customRequire = (name) => (name === 'react' ? fakeReact : require(name));
  new Function('exports', 'require', 'module', hookOut.outputFiles[0].text)(
    mod.exports,
    customRequire,
    mod
  );

  let latest;
  function render(opts) {
    for (let pass = 0; pass < 4; pass++) {
      hookIndex = 0;
      pendingEffects = [];
      latest = mod.exports.useSaveState(opts);
      if (pendingEffects.length === 0) break;
      const run = pendingEffects.slice();
      pendingEffects = [];
      for (const item of run) {
        if (typeof cleanups[item.idx] === 'function') {
          cleanups[item.idx]();
          cleanups[item.idx] = null;
        }
        const cleanupFn = item.fn();
        if (typeof cleanupFn === 'function') cleanups[item.idx] = cleanupFn;
      }
    }
    return latest;
  }

  return { render };
}

async function runAll() {
  // ── 1. Correction 1: Attendance HTTP 409 conflict notification survives server refresh ──
  assert.strictEqual(isAttendanceAlreadySavedConflict({ code: 'ATTENDANCE_ALREADY_SAVED', status: 409 }), true);
  assert.strictEqual(isAttendanceAlreadySavedConflict({ status: 409 }), true);
  assert.strictEqual(isAttendanceAlreadySavedConflict({ code: 'ATTENDANCE_ALREADY_SAVED' }), true);
  assert.strictEqual(isAttendanceAlreadySavedConflict({ status: 400, code: 'VALIDATION_ERROR' }), false);
  assert.strictEqual(isAttendanceAlreadySavedConflict({ status: 500 }), false);

  const attHost = createHookHost();
  let bannerError = null;
  let bannerMessage = 'Previous message';
  let postCalls = 0;
  let loadCalls = 0;
  let lastLoadOptions = null;

  let attRef = null;
  const loadAttendanceSheet = async (classId, date, options) => {
    loadCalls++;
    lastLoadOptions = options || {};
    if (options?.clearError !== false) {
      bannerError = null;
    }
    // Simulate server returning the already-saved attendance register
    attRef.syncFromServer(
      {
        recorded: true,
        records: { 10: 'Present', 11: 'Absent' },
        remarks: { 10: 'Saved by other tab', 11: '' },
      },
      { force: true }
    );
    attRef.exitEditMode();
  };

  const attOpts = {
    initialValue: { recorded: false, records: {}, remarks: {} },
    enabled: true,
    warnOnUnload: true,
    initialEditing: false,
    exitEditOnCleanSave: true,
    onSave: async () => {
      postCalls++;
      const conflictErr = new Error('Daily attendance for this class and date has already been saved.');
      conflictErr.status = 409;
      conflictErr.code = 'ATTENDANCE_ALREADY_SAVED';
      if (isAttendanceAlreadySavedConflict(conflictErr)) {
        await handleAttendanceAlreadySavedConflict(conflictErr, {
          classId: '42',
          date: '2026-12-29',
          setMessage: (m) => { bannerMessage = m; },
          setError: (e) => { bannerError = e; },
          loadAttendanceSheet,
        });
      }
      throw conflictErr;
    },
  };

  attRef = attHost.render(attOpts);
  attRef.syncFromServer({ recorded: false, records: {}, remarks: {} }, { force: true });
  attRef.setDraft({
    recorded: true,
    records: { 10: 'Late', 11: 'Present' },
    remarks: { 10: 'Stale local draft', 11: '' },
  });
  attRef.enterEditMode();
  attRef = attHost.render(attOpts);
  assert.strictEqual(attRef.isDirty, true);

  // Trigger save -> hits 409 -> refreshes from server -> conflict message survives!
  const saveResult = await attRef.save();
  assert.strictEqual(saveResult, false);
  attRef = attHost.render(attOpts);

  assert.strictEqual(loadCalls, 1, '409 must trigger server refresh');
  assert.strictEqual(lastLoadOptions.syncDraft, true);
  assert.strictEqual(lastLoadOptions.clearError, false);
  assert.strictEqual(bannerMessage, null, 'Stale success message must be cleared on 409');
  assert.strictEqual(
    bannerError,
    'Daily attendance for this class and date has already been saved.',
    '409 conflict notification must survive loadAttendanceSheet refresh'
  );
  assert.strictEqual(attRef.status, 'saved', 'Saved-state must sync cleanly to server record');
  assert.strictEqual(attRef.isEditing, false, 'Edit mode must exit after 409 sync');
  assert.strictEqual(attRef.draft.records[10], 'Present', 'Server data must replace stale local draft');
  assert.strictEqual(attRef.draft.remarks[10], 'Saved by other tab');

  // Verify no stale draft can be saved after conflict synchronization
  const callsAfterConflict = postCalls;
  assert.strictEqual(await attRef.save(), false, 'Clean post-conflict sheet must not re-submit stale draft');
  assert.strictEqual(postCalls, callsAfterConflict);

  // Verify ordinary loadAttendanceSheet still clears previous error by default
  await loadAttendanceSheet('42', '2026-12-29');
  assert.strictEqual(bannerError, null, 'Ordinary loadAttendanceSheet must clear previous error by default');

  // ── 2. Correction 2: Marks unlock transition (submitted/published -> unrecorded) ──
  assert.strictEqual(
    shouldAutoEnterResultsEditMode({ pendingAutoEdit: true, overallStatus: 'unrecorded', resultsLocked: false, hasStudents: true }),
    true
  );
  assert.strictEqual(
    shouldAutoEnterResultsEditMode({ pendingAutoEdit: true, overallStatus: 'submitted', resultsLocked: true, hasStudents: true }),
    false
  );
  assert.strictEqual(
    shouldAutoEnterResultsEditMode({ pendingAutoEdit: true, overallStatus: 'published', resultsLocked: true, hasStudents: true }),
    false
  );
  assert.strictEqual(
    shouldAutoEnterResultsEditMode({ pendingAutoEdit: true, overallStatus: 'draft', resultsLocked: false, hasStudents: true }),
    false
  );
  assert.strictEqual(
    shouldAutoEnterResultsEditMode({ pendingAutoEdit: true, overallStatus: 'unrecorded', resultsLocked: false, hasStudents: false }),
    false
  );
  assert.strictEqual(
    shouldAutoEnterResultsEditMode({ pendingAutoEdit: false, overallStatus: 'unrecorded', resultsLocked: false, hasStudents: true }),
    false
  );

  // Full state-transition simulation with real useSaveState across renders
  const marksHost = createHookHost();
  let overallStatus = 'submitted';
  let hasStudents = true;
  let pendingAutoEdit = false;

  function renderMarksCycle() {
    const resultsLocked = overallStatus === 'submitted' || overallStatus === 'published';
    const state = marksHost.render({
      initialValue: { marks: {}, remarks: {} },
      enabled: !resultsLocked,
      warnOnUnload: !resultsLocked && hasStudents,
      initialEditing: false,
      exitEditOnCleanSave: true,
      onSave: async (v) => v,
    });
    // Mirror TeacherPortal's scoped useEffect
    if (pendingAutoEdit) {
      if (
        shouldAutoEnterResultsEditMode({
          pendingAutoEdit,
          overallStatus,
          resultsLocked,
          hasStudents,
        })
      ) {
        state.enterEditMode();
      }
      pendingAutoEdit = false;
      return marksHost.render({
        initialValue: { marks: {}, remarks: {} },
        enabled: !resultsLocked,
        warnOnUnload: !resultsLocked && hasStudents,
        initialEditing: false,
        exitEditOnCleanSave: true,
        onSave: async (v) => v,
      });
    }
    return state;
  }

  // Start locked (submitted)
  let mState = renderMarksCycle();
  assert.strictEqual(mState.isEditing, false);

  // Admin unlocks -> server returns unrecorded -> Load Students runs
  mState.syncFromServer({ marks: { 1: '' }, remarks: { 1: '' } }, { force: true });
  overallStatus = 'unrecorded';
  hasStudents = true;
  pendingAutoEdit = true;
  mState = renderMarksCycle();
  assert.strictEqual(mState.isEditing, true, 'Unlocked submitted->unrecorded sheet must auto-enter edit mode');
  assert.strictEqual(pendingAutoEdit, false, 'Pending auto-edit flag must be consumed');

  // Transition to published -> stays strictly read-only
  mState.syncFromServer({ marks: { 1: '85' }, remarks: { 1: 'Great' } }, { force: true });
  overallStatus = 'published';
  pendingAutoEdit = false;
  mState.exitEditMode();
  mState = renderMarksCycle();
  assert.strictEqual(mState.isEditing, false, 'Published sheet must remain locked/read-only');

  // Unlock published -> unrecorded -> auto-enters edit mode
  mState.syncFromServer({ marks: { 1: '' }, remarks: { 1: '' } }, { force: true });
  overallStatus = 'unrecorded';
  pendingAutoEdit = true;
  mState = renderMarksCycle();
  assert.strictEqual(mState.isEditing, true, 'Unlocked published->unrecorded sheet must auto-enter edit mode');

  // Reloading an existing draft does NOT unexpectedly auto-enter edit mode
  mState.syncFromServer({ marks: { 1: '72' }, remarks: { 1: 'Draft' } }, { force: true });
  overallStatus = 'draft';
  pendingAutoEdit = false;
  mState.exitEditMode();
  mState = renderMarksCycle();
  assert.strictEqual(mState.isEditing, false, 'Existing draft load must not auto-enter edit mode');

  console.log('STEP2C_POLISH_RUNTIME_PASSED=ALL');
}

runAll().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", js_driver],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Step 2C polish runtime test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "STEP2C_POLISH_RUNTIME_PASSED=ALL" in proc.stdout


def test_step2d_runtime_report_card_submissions_boarding_and_library():
    """
    Stage 6 Step 2D runtime tests (esbuild + Node.js) executing the REAL exported
    helpers from AdminPortal.tsx, TeacherSubmissionsModal.tsx, and
    BoardingAccommodationPanel.tsx alongside the REAL useSaveState.ts:
    - WP-2D-1: Report card nested subject & remarks dirty tracking, HTTP 400 retry,
      duplicate-save block, and modal close guard (saving + dirty confirm).
    - WP-2D-2: Per-student submission baseline, dirty detection, Student A save
      clearing only Student A while preserving Student B's unsaved draft.
    - WP-2D-3: Boarding house useSaveState dirty/save/error/reset lifecycle.
    - WP-2D-4: Library accession sequence useSaveState prefix/pad_width dirty,
      save, failure preservation, and duplicate-save blocking.
    """
    root = Path(__file__).resolve().parents[1]
    node_bin = _find_node_binary()
    assert node_bin is not None, "Node.js binary is required"

    js_driver = r"""
const assert = require('assert');
const path = require('path');
const esbuild = require(path.resolve('frontend/node_modules/esbuild'));

const hookOut = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/hooks/useSaveState.ts')],
  bundle: true,
  format: 'cjs',
  external: ['react'],
  write: false,
});

const adminOut = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/pages/AdminPortal.tsx')],
  bundle: false,
  format: 'cjs',
  write: false,
});

const subsOut = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/components/TeacherSubmissionsModal.tsx')],
  bundle: false,
  format: 'cjs',
  write: false,
});

const boardingOut = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/components/BoardingAccommodationPanel.tsx')],
  bundle: false,
  format: 'cjs',
  write: false,
});

global.window = { addEventListener() {}, removeEventListener() {} };

function createHookHost() {
  let hookIndex = 0;
  const states = [];
  const memos = [];
  const refs = [];
  const effects = [];
  const cleanups = [];
  let pendingEffects = [];

  function depsChanged(prev, next) {
    if (!prev || !next || prev.length !== next.length) return true;
    for (let i = 0; i < next.length; i++) {
      if (!Object.is(prev[i], next[i])) return true;
    }
    return false;
  }

  const fakeReact = {
    useState(initial) {
      const idx = hookIndex++;
      if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial;
      const setState = (val) => {
        states[idx] = typeof val === 'function' ? val(states[idx]) : val;
      };
      return [states[idx], setState];
    },
    useMemo(factory, deps) {
      const idx = hookIndex++;
      if (!memos[idx] || depsChanged(memos[idx].deps, deps)) {
        memos[idx] = { deps, value: factory() };
      }
      return memos[idx].value;
    },
    useCallback(fn, deps) {
      return fakeReact.useMemo(() => fn, deps);
    },
    useRef(initial) {
      const idx = hookIndex++;
      if (!(idx in refs)) refs[idx] = { current: initial };
      return refs[idx];
    },
    useEffect(fn, deps) {
      const idx = hookIndex++;
      if (!effects[idx] || depsChanged(effects[idx].deps, deps)) {
        effects[idx] = { deps };
        pendingEffects.push({ idx, fn });
      }
    },
  };

  const mod = { exports: {} };
  const customRequire = (name) => (name === 'react' ? fakeReact : require(name));
  new Function('exports', 'require', 'module', hookOut.outputFiles[0].text)(
    mod.exports,
    customRequire,
    mod
  );

  let latest;
  function render(opts) {
    for (let pass = 0; pass < 4; pass++) {
      hookIndex = 0;
      pendingEffects = [];
      latest = mod.exports.useSaveState(opts);
      if (pendingEffects.length === 0) break;
      const run = pendingEffects.slice();
      pendingEffects = [];
      for (const item of run) {
        if (typeof cleanups[item.idx] === 'function') {
          cleanups[item.idx]();
          cleanups[item.idx] = null;
        }
        const cleanupFn = item.fn();
        if (typeof cleanupFn === 'function') cleanups[item.idx] = cleanupFn;
      }
    }
    return latest;
  }

  return { render, exports: mod.exports };
}

const baseHost = createHookHost();
const noop = () => null;
const dummyProxy = new Proxy({}, { get: () => noop });

const loadModule = (code) => {
  const mod = { exports: {} };
  const req = (name) => {
    if (name.includes('useSaveState')) return baseHost.exports;
    return dummyProxy;
  };
  new Function('exports', 'require', 'module', code)(mod.exports, req, mod);
  return mod.exports;
};

const { canDismissProtectedModal } = loadModule(adminOut.outputFiles[0].text);
const {
  getSubmissionBaseline,
  isSubmissionDraftDirty,
  clearSavedSubmissionDraft,
  countDirtySubmissionDrafts,
} = loadModule(subsOut.outputFiles[0].text);
const { EMPTY_BOARDING_HOUSE_DRAFT } = loadModule(boardingOut.outputFiles[0].text);

async function runAll() {
  // ── WP-2D-1: Admin Report Card Editor ──
  const rcHost = createHookHost();
  let rcCalls = 0;
  let rcMode = '400';
  let rcDeferred = null;
  const rcOpts = {
    initialValue: {
      subjects: [],
      newSubjectId: '',
      newExamId: '',
      newMarks: '',
      newRemarks: '',
      classTeacherRemark: '',
      headteacherRemark: '',
    },
    enabled: true,
    warnOnUnload: true,
    onSave: async (submitted) => {
      rcCalls++;
      if (rcMode === '400') {
        const err = new Error('Marks must be between 0 and 100.');
        err.status = 400;
        throw err;
      }
      if (rcMode === 'deferred') {
        return new Promise((resolve) => {
          rcDeferred = { resolve, submitted };
        });
      }
      return submitted;
    },
  };

  let rc = rcHost.render(rcOpts);
  rc.syncFromServer(
    {
      subjects: [
        { result_id: 1, subject_name: 'Math', marks: '78', remarks: 'Good' },
        { result_id: 2, subject_name: 'English', marks: '82', remarks: '' },
      ],
      newSubjectId: '',
      newExamId: '5',
      newMarks: '',
      newRemarks: '',
      classTeacherRemark: 'Well done',
      headteacherRemark: 'Promoted',
    },
    { force: true }
  );
  rc = rcHost.render(rcOpts);
  assert.strictEqual(rc.isDirty, false, 'Initial report card editor must be clean');
  assert.strictEqual(canDismissProtectedModal({ isSaving: false, isDirty: false }), true);

  // Nested subject change marks editor dirty
  rc.setDraft((prev) => {
    const next = [...prev.subjects];
    next[0] = { ...next[0], marks: '120' };
    return { ...prev, subjects: next };
  });
  rc = rcHost.render(rcOpts);
  assert.strictEqual(rc.isDirty, true, 'Nested subject score edit must mark dirty');
  assert.strictEqual(rc.status, 'unsaved');

  // Dirty close requires confirmation
  assert.strictEqual(
    canDismissProtectedModal({ isSaving: false, isDirty: true, confirmFn: () => false }),
    false
  );
  assert.strictEqual(
    canDismissProtectedModal({ isSaving: false, isDirty: true, confirmFn: () => true }),
    true
  );

  // HTTP 400 preserves draft and allows retry
  assert.strictEqual(await rc.save(), false);
  rc = rcHost.render(rcOpts);
  assert.strictEqual(rc.status, 'error');
  assert.strictEqual(rc.draft.subjects[0].marks, '120', 'HTTP 400 must preserve nested draft');

  // Fix score + edit remarks -> deferred save blocks close & duplicate save
  rc.setDraft((prev) => {
    const next = [...prev.subjects];
    next[0] = { ...next[0], marks: '88' };
    return { ...prev, subjects: next, headteacherRemark: 'Excellent progress' };
  });
  rc = rcHost.render(rcOpts);
  rcMode = 'deferred';
  const pRc = rc.save();
  rc = rcHost.render(rcOpts);
  assert.strictEqual(rc.isSaving, true);
  assert.strictEqual(
    canDismissProtectedModal({ isSaving: true, isDirty: true, confirmFn: () => true }),
    false,
    'Modal cannot close while saving'
  );
  const callsBeforeDup = rcCalls;
  assert.strictEqual(await rc.save(), false, 'Duplicate report card save must be blocked');
  assert.strictEqual(rcCalls, callsBeforeDup);

  rcDeferred.resolve(rcDeferred.submitted);
  assert.strictEqual(await pRc, true);
  rc = rcHost.render(rcOpts);
  assert.strictEqual(rc.status, 'saved');
  assert.strictEqual(rc.isDirty, false);

  // ── WP-2D-2: Teacher Submissions Grading Modal ──
  const subA = { id: 101, marks: 70, feedback: 'Initial', allow_resubmit: false };
  const subB = { id: 102, marks: null, feedback: '', allow_resubmit: false };
  const roster = [
    { student_id: 1, latest_submission: subA },
    { student_id: 2, latest_submission: subB },
  ];

  assert.deepStrictEqual(getSubmissionBaseline(subA), {
    marks: '70',
    feedback: 'Initial',
    allow_resubmit: false,
  });
  assert.strictEqual(isSubmissionDraftDirty(subA, getSubmissionBaseline(subA)), false);

  let gradeInputs = {
    101: { marks: '85', feedback: 'Great work', allow_resubmit: false },
    102: { marks: '64', feedback: 'Review step 2', allow_resubmit: true },
  };
  assert.strictEqual(isSubmissionDraftDirty(subA, gradeInputs[101]), true);
  assert.strictEqual(isSubmissionDraftDirty(subB, gradeInputs[102]), true);
  assert.strictEqual(countDirtySubmissionDrafts(roster, gradeInputs), 2);

  // Saving Student A clears ONLY Student A and preserves Student B
  gradeInputs = clearSavedSubmissionDraft(gradeInputs, 101);
  assert.strictEqual(101 in gradeInputs, false, 'Student A draft must be cleared after save');
  assert.strictEqual(gradeInputs[102].marks, '64', 'Student B draft must survive Student A save');
  assert.strictEqual(gradeInputs[102].feedback, 'Review step 2');
  assert.strictEqual(countDirtySubmissionDrafts(roster, gradeInputs), 1);

  // ── WP-2D-3: Boarding House Form useSaveState ──
  const bhHost = createHookHost();
  let bhFail = true;
  const bhOpts = {
    initialValue: EMPTY_BOARDING_HOUSE_DRAFT,
    enabled: true,
    warnOnUnload: true,
    onSave: async () => {
      if (bhFail) throw new Error('House code already exists');
      return { ...EMPTY_BOARDING_HOUSE_DRAFT };
    },
  };
  let bh = bhHost.render(bhOpts);
  assert.strictEqual(bh.isDirty, false, 'House form starts clean');
  bh.setDraft({ ...EMPTY_BOARDING_HOUSE_DRAFT, name: 'Zambezi Boys', code: 'ZAM-B' });
  bh = bhHost.render(bhOpts);
  assert.strictEqual(bh.isDirty, true);
  assert.strictEqual(await bh.save(), false);
  bh = bhHost.render(bhOpts);
  assert.strictEqual(bh.status, 'error');
  assert.strictEqual(bh.draft.code, 'ZAM-B', 'Failed house save preserves draft');
  bhFail = false;
  assert.strictEqual(await bh.save(), true);
  bh = bhHost.render(bhOpts);
  assert.strictEqual(bh.status, 'saved');
  assert.strictEqual(bh.isDirty, false);

  // ── WP-2D-4: Library Accession Sequence useSaveState ──
  const seqHost = createHookHost();
  let seqCalls = 0;
  let seqDeferred = null;
  let seqMode = 'reject';
  const seqOpts = {
    initialValue: { prefix: 'LIB', pad_width: '6' },
    enabled: true,
    warnOnUnload: true,
    onSave: async (submitted) => {
      seqCalls++;
      if (seqMode === 'reject') throw new Error('Invalid padding width');
      if (seqMode === 'deferred') {
        return new Promise((resolve) => {
          seqDeferred = { resolve, submitted };
        });
      }
      return submitted;
    },
  };
  let seq = seqHost.render(seqOpts);
  seq.syncFromServer({ prefix: 'SCH', pad_width: '5' }, { force: true });
  seq = seqHost.render(seqOpts);
  assert.strictEqual(seq.isDirty, false, 'Sequence form starts clean after sync');

  // Prefix change marks dirty; failure preserves values
  seq.setDraft({ prefix: 'LIBX', pad_width: '5' });
  seq = seqHost.render(seqOpts);
  assert.strictEqual(seq.isDirty, true);
  assert.strictEqual(await seq.save(), false);
  seq = seqHost.render(seqOpts);
  assert.strictEqual(seq.status, 'error');
  assert.strictEqual(seq.draft.prefix, 'LIBX');

  // Padding width change + deferred save blocks duplicate saves
  seq.setDraft({ prefix: 'LIBX', pad_width: '7' });
  seq = seqHost.render(seqOpts);
  seqMode = 'deferred';
  const pSeq = seq.save();
  seq = seqHost.render(seqOpts);
  assert.strictEqual(seq.isSaving, true);
  const seqBeforeDup = seqCalls;
  assert.strictEqual(await seq.save(), false, 'Duplicate sequence save must be blocked');
  assert.strictEqual(seqCalls, seqBeforeDup);
  seqDeferred.resolve(seqDeferred.submitted);
  assert.strictEqual(await pSeq, true);
  seq = seqHost.render(seqOpts);
  assert.strictEqual(seq.status, 'saved');
  assert.strictEqual(seq.isDirty, false);

  console.log('STEP2D_RUNTIME_PASSED=ALL');
}

runAll().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", js_driver],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Step 2D runtime test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "STEP2D_RUNTIME_PASSED=ALL" in proc.stdout


def test_step2d_integration_guards_report_card_submissions_boarding_and_library():
    """
    Verify Stage 6 Step 2D wiring in AdminPortal.tsx, TeacherSubmissionsModal.tsx,
    BoardingAccommodationPanel.tsx, and LibraryInventoryPanel.tsx while preserving
    existing Stage 6 Steps 2A-2C and read-only portals.
    """
    root = Path(__file__).resolve().parents[1]
    admin_tsx = (root / "frontend" / "src" / "pages" / "AdminPortal.tsx").read_text(encoding="utf-8")
    subs_tsx = (root / "frontend" / "src" / "components" / "TeacherSubmissionsModal.tsx").read_text(encoding="utf-8")
    boarding_tsx = (root / "frontend" / "src" / "components" / "BoardingAccommodationPanel.tsx").read_text(encoding="utf-8")
    library_tsx = (root / "frontend" / "src" / "components" / "LibraryInventoryPanel.tsx").read_text(encoding="utf-8")

    # WP-2D-1: AdminPortal Report Card Editor
    assert "export function canDismissProtectedModal(" in admin_tsx
    assert "const rcEditSave = useSaveState<ReportCardEditDraft>(" in admin_tsx
    assert "handleCloseRcEditModal" in admin_tsx
    assert "disabled={rcEditSave.isSaving || !rcEditSave.isDirty}" in admin_tsx

    # WP-2D-2: TeacherSubmissionsModal
    assert "clearSavedSubmissionDraft" in subs_tsx
    assert "isSubmissionDraftDirty" in subs_tsx
    assert "handleRequestClose" in subs_tsx
    assert "SaveStateIndicator" in subs_tsx
    assert "if (savingId !== null) return;" in subs_tsx
    assert "if (!assignment?.id || togglingSetting) return;" in subs_tsx

    # WP-2D-3: BoardingAccommodationPanel & AdminPortal parent guard
    assert "onUnsavedChange?: (dirtyOrSaving: boolean) => void;" in boarding_tsx
    assert "const houseSave = useSaveState<BoardingHouseDraft>(" in boarding_tsx
    assert "handleSelectSubTab" in boarding_tsx
    assert "roomSaving" in boarding_tsx
    assert "bedSaving" in boarding_tsx
    assert "allocSaving" in boarding_tsx
    assert "checkoutSaving" in boarding_tsx
    assert "transferSaving" in boarding_tsx
    assert "archiveSaving" in boarding_tsx
    assert "loading={archiveSaving}" in boarding_tsx
    assert "const [boardingHasUnsaved, setBoardingHasUnsaved] = useState(false);" in admin_tsx
    assert "onUnsavedChange={setBoardingHasUnsaved}" in admin_tsx
    assert "activeTab === 'boarding' && boardingHasUnsaved" in admin_tsx

    # WP-2D-4: LibraryInventoryPanel
    assert "const seqSave = useSaveState<{ prefix: string; pad_width: string }>(" in library_tsx
    assert "SaveStateIndicator" in library_tsx
    assert "disabled={seqSave.isSaving || !seqSave.isDirty}" in library_tsx
    assert "copySaving" in library_tsx
    assert "if (!copySaving) setEditingCopy(null);" in library_tsx




