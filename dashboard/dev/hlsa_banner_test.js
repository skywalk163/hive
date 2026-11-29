#!/usr/bin/env node
/* T-0354 同步健康度四档分支的纯函数行为测试（零依赖，不需要 jsdom / 浏览器）。
 *
 * app.js 是 IIFE，内部函数不外露。这里把
 *     // === SYNC HEALTH PURE BEGIN ===  ...  // === SYNC HEALTH PURE END ===
 * 之间那段**纯函数**（不碰 DOM / 网络 / 闭包变量）原样抠出来，在 node 的 vm 里
 * 求值后逐条断言。它和 tests/test_dashboard_hlsa.py 的静态断言互补：
 *   - Python 侧钉「四档文案在不在、旧的拉取提示是否清零」（不依赖 node）；
 *   - 这个脚本钉「给什么输入落哪个分支」（可选，装了 node 就能跑）。
 *
 * 用法：node dashboard/dev/hlsa_banner_test.js
 * 退出码 0 = 全过；1 = 有断言失败（会打印到 stderr）。
 */
'use strict';

var fs = require('fs');
var path = require('path');
var vm = require('vm');

var APP = path.join(__dirname, '..', 'app.js');
var BEGIN = '// === SYNC HEALTH PURE BEGIN ===';
var END = '// === SYNC HEALTH PURE END ===';

var failures = 0;
var checks = 0;

function ok(cond, msg) {
  checks += 1;
  if (!cond) {
    failures += 1;
    console.error('FAIL: ' + msg);
  }
}

function eq(actual, expected, msg) {
  ok(actual === expected, msg + '（期望 ' + JSON.stringify(expected) +
     '，实际 ' + JSON.stringify(actual) + '）');
}

function contains(haystack, needle, msg) {
  ok(String(haystack || '').indexOf(needle) !== -1,
     msg + '（应包含 ' + JSON.stringify(needle) + '，实际 ' + JSON.stringify(haystack) + '）');
}

function notContains(haystack, needle, msg) {
  ok(String(haystack || '').indexOf(needle) === -1,
     msg + '（不应包含 ' + JSON.stringify(needle) + '，实际 ' + JSON.stringify(haystack) + '）');
}

function loadPure() {
  var src = fs.readFileSync(APP, 'utf8');
  var start = src.indexOf(BEGIN);
  var stop = src.indexOf(END);
  if (start < 0 || stop < 0 || stop <= start) {
    console.error('FAIL: app.js 里找不到 SYNC HEALTH 纯函数区块的 BEGIN/END 标记');
    process.exit(1);
  }
  var code = src.slice(start + BEGIN.length, stop);
  var sandbox = {
    Date: Date, Math: Math, Number: Number, Object: Object,
    String: String, Array: Array, JSON: JSON,
    isFinite: isFinite, isNaN: isNaN, parseFloat: parseFloat
  };
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: 'app.js#sync-health' });
  return sandbox;
}

function iso(msAgo) {
  return new Date(Date.now() - (msAgo || 0)).toISOString();
}

function main() {
  var api = loadPure();
  var mode = api.syncHealthMode;
  var banner = api.syncHealthBanner;
  var chip = api.syncHealthChip;
  var seqOf = api.syncSeqOf;
  var retry = api.syncRetryText;

  // ---------------- 1) 同步正常：横幅隐藏，顶栏有 seq / 最后同步 / 档位 ----------------
  var healthy = { lsdb_seq: 12, last_sync_at: iso(3 * 60 * 1000), tier: 'T1',
                  behind: 0, reason: 'synced' };
  eq(mode(healthy), 'ok', '同步正常应判 ok');
  eq(banner(healthy), null, '同步正常时横幅必须隐藏（返回 null）');
  var chipOk = chip(healthy, { nowMs: Date.now() });
  contains(chipOk.text, 'LSDB seq 12', '顶栏应显示 LSDB seq');
  contains(chipOk.text, '最后同步 3 分钟前', '顶栏应显示最后同步的相对时间');
  contains(chipOk.text, '档位 T1', '顶栏应显示档位');
  eq(seqOf(healthy), 12, 'syncSeqOf 应取到 lsdb_seq');

  // ---------------- 2) 同步滞后：不叫用户去 pull，只给自动重试倒计时 ----------------
  var behind = { lsdb_seq: 13, tier: 'T0', behind: 3, reason: 'syncing' };
  eq(mode(behind), 'behind', 'behind>0 应判 behind');
  var behindView = banner(behind, { retryInSeconds: 12 });
  eq(behindView.mode, 'behind', '滞后横幅 mode 应为 behind');
  contains(behindView.text, '状态同步中', '滞后横幅文案');
  contains(behindView.text, '已落后 3 条', '滞后横幅应给出落后条数');
  contains(behindView.text, '约 12 秒后自动重试', '滞后横幅应给自动重试倒计时');
  contains(banner(behind, { retryInSeconds: -1 }).text, '自动刷新已暂停',
           '自动刷新被关掉时不能承诺自动重试');
  eq(retry(0), '稍后自动重试', '倒计时未知时的兜底文案');

  // ---------------- 3) 本地有未提交改动：不是故障，也不提供一键拉取 ----------------
  var dirty = { lsdb_seq: 14, reason: 'dirty', local_dirty: true, behind: 2 };
  eq(mode(dirty), 'dirty', 'local_dirty 应判 dirty（脏优先于落后条数）');
  var dirtyView = banner(dirty);
  contains(dirtyView.text, '本地有未提交改动，自动同步已跳过', '本地脏的横幅文案');
  contains(dirtyView.text, '改动的主人', '本地脏应提示联系改动主人');

  // ---------------- 3b) 脏，但没有任何待传入提交：不该播报成事故 ----------------
  // 后端 status 路径在「工作区脏、但已与 origin/main 一致」时给 behind=false，
  // 这一轮根本没有「被跳过的同步」；以前照样弹「自动同步已跳过」。
  eq(banner({ state: 'dirty', local_dirty: true, behind: 0,
              reason: '工作区有未提交改动，但已与 origin/main 一致，无需同步' }),
     null, '脏但已与 origin/main 一致时横幅必须隐藏');
  eq(banner({ state: 'dirty', local_dirty: true, behind: false }), null,
     'behind 为布尔 false 时同样视为「已知 0」');
  ok(banner({ state: 'dirty', local_dirty: true }) !== null,
     'behind 缺失（未知）时必须保守保留横幅，不能当成 0 瞒掉');
  ok(banner({ state: 'dirty', local_dirty: true, behind: 0, blocked: true }) !== null,
     '重叠（blocked）时即使 behind=0 也必须报');
  contains(chip({ state: 'dirty', local_dirty: true, behind: 0 }).text, '本地未提交',
           '脏但已一致时顶栏仍标「本地未提交」（事实保留，不升级为告警）');

  // ---------------- 4) 本地与 origin 分叉：需人工裁决 + 两个 sha ----------------
  var diverged = {
    lsdb_seq: 15, reason: 'diverged', diverged: true,
    head_sha: 'abcdef1234567890', remote_sha: 'fedcba0987654321'
  };
  eq(mode(diverged), 'diverged', 'diverged 应判分叉');
  var divView = banner(diverged);
  eq(divView.level, 'danger', '分叉是唯一的危险档');
  contains(divView.text, '分叉', '分叉横幅文案');
  contains(divView.text, '人工裁决', '分叉必须写清「需人工裁决」');
  contains(divView.mono.join(' / '), 'head abcdef1', '分叉横幅应给 head_sha');
  contains(divView.mono.join(' / '), 'origin fedcba0', '分叉横幅应给 remote_sha');

  // ---------------- 4b) 分叉「可裁决化」：冲突卡号/文件 + 明确裁决入口（T-0563） ----------------
  // 用户反馈「横幅老出来、体验不好」：横幅不是误报，是真分叉；缺的是
  // 「撞了哪些卡」和「去哪裁决」。这两个必须能看见，档位仍是 danger。
  var divDetail = {
    lsdb_seq: 15, state: 'clean-diverged', reason: 'diverged', diverged: true,
    head_sha: 'abcdef1234567890', remote_sha: 'fedcba0987654321',
    repo_path: '/home/skywalk/dswork/hive', merge_base: '1111111222222',
    diverged_tasks: ['T-0554', 'T-0555', 'T-0556', 'T-0557'],
    diverged_files: ['tasks/T-0554.md', 'tasks/T-0555.md', 'tasks/T-0556.md',
                     'tasks/T-0557.md', 'hive_repos.py'],
    local_only_files: ['dashboard/app.js'],
    remote_only_files: ['tests/test_cluster.py']
  };
  var dv = banner(divDetail);
  eq(dv.level, 'danger', '分叉无论给不给细节都保持 danger 档（不许降级成 warn）');
  contains(dv.text, '分叉', '带细节的分叉横幅仍要说清是分叉');
  contains(dv.text, '人工裁决', '带细节的分叉横幅仍要写「需人工裁决」');
  contains(dv.text, 'T-0554..T-0557', '连续卡号应压成区间展示');
  contains(dv.text, '看板不会自动 merge / reset', '要保留「不会自动 merge/reset」这句解释');
  contains(dv.text, '是故意的', '文案要说清不自动合并是故意护栏（降低「像故障」的观感）');
  contains(dv.text, '/home/skywalk/dswork/hive', '裁决入口要给协调仓路径');
  contains(dv.text, '保留双方', '裁决入口要给出可选处置方式（保留双方 / 让号重发）');
  contains(dv.text, '备份后追平', '裁决入口要给出可选处置方式');
  contains(dv.text, '裁决后刷新看板', '要说明裁决后怎么让看板恢复');
  contains(dv.mono.join(' / '), '冲突卡 T-0554..T-0557', '冲突卡号要进横幅（mono 行）');
  contains(dv.mono.join(' / '), '冲突文件 tasks/T-0554.md 等 5 个',
           '冲突文件要进横幅（首个文件 + 总数）');
  contains(dv.mono.join(' / '), 'head abcdef1', '分叉细节里仍保留 head_sha');
  contains(dv.mono.join(' / '), 'origin fedcba0', '分叉细节里仍保留 remote_sha');
  notContains(dv.text, 'git pull', '分叉文案不许给「跑 git pull」这种无差别指令');
  notContains(dv.text, 'sync-repos', '分叉文案不许给 sync-repos 这种无差别指令');

  // 只有 diverged_files、没有 diverged_tasks：前端自己从 tasks/T-xxxx.md 捞卡号
  var fromFiles = {
    state: 'clean-diverged', reason: 'diverged',
    head_sha: 'aaaaaaa1111', remote_sha: 'bbbbbbb2222',
    diverged_files: ['tasks/T-0100.md', 'tasks/T-0102.md', 'hive.py']
  };
  contains(banner(fromFiles).text, 'T-0100、T-0102',
           '后端只给文件时也能把 tasks/*.md 收成卡号');
  notContains(banner(fromFiles).text, 'T-0101', '没撞的卡号绝不能凭空出现');

  // 旧后端（只有两个 sha）：退回原本文案，不报错、不编卡号
  var oldDiv = {
    state: 'clean-diverged', reason: 'diverged', diverged: true,
    head_sha: 'abcdef1234567890', remote_sha: 'fedcba0987654321'
  };
  var oldView = banner(oldDiv);
  eq(oldView.level, 'danger', '旧后端分叉仍是 danger');
  contains(oldView.text, '需人工裁决', '旧后端退回「需人工裁决」老文案');
  notContains(oldView.text, '冲突卡', '没有细节字段时不许编造冲突卡');
  notContains(oldView.text, '冲突文件', '没有细节字段时不许编造冲突文件');
  eq(oldView.mono.length, 2, '旧后端仍只给两个 sha');
  eq(banner({ state: 'clean-diverged', reason: 'diverged',
              diverged_files: [], diverged_tasks: [] }).mono.length, 2,
     '空数组视同没有细节（退回两-sha 文案）');

  // 顶栏 chip 也要能看出「分叉待裁决」是哪几张卡
  contains(chip(divDetail).text, '分叉待裁决 T-0554..T-0557',
           '顶栏 chip 应带上撞号卡号');

  // ---------------- 5) 旧后端没有 sync_health：降级到 local_stale，不白屏 ----------------
  eq(mode(null), 'legacy', '没有 sync_health 应判 legacy');
  eq(mode({ degraded: true }), 'legacy', 'degraded 记录应判 legacy');
  eq(banner(null, { legacyLocalStale: false }), null,
     '旧后端且未落后时不该有横幅');
  var legacyView = banner(null, { legacyLocalStale: true });
  contains(legacyView.text, '同步健康度不可用（旧版后端）', '旧后端降级文案');
  contains(legacyView.text, '落后 origin/main', '旧后端降级要保留事实描述');
  contains(chip(null).text, '旧版后端', '旧后端顶栏降级文案');

  // ---------------- 6) 四档文案里不许再出现无差别的「去拉一下」 ----------------
  [behindView, dirtyView, divView, legacyView].forEach(function (view, i) {
    notContains(view.text, 'git pull', '第 ' + (i + 1) + ' 档文案不许出现 git pull');
    notContains(view.text, 'sync-repos', '第 ' + (i + 1) + ' 档文案不许出现 sync-repos');
  });

  // ---------------- 7) 显式 status/state 优先（给后端留前向兼容口） ----------------
  eq(mode({ status: 'ok', reason: 'dirty' }), 'ok', '显式 status=ok 优先于 reason');
  eq(mode({ status: 'dirty', diverged: true }), 'dirty', '显式 status 优先于启发式');

  if (failures) {
    console.error('\n' + failures + ' / ' + checks + ' 项断言失败');
    process.exit(1);
  }
  console.log('ALL SYNC HEALTH UI CHECKS PASSED (' + checks + ' 项断言)');
}

main();
