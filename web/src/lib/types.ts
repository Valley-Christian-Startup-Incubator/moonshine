/** Shared (client-safe) types for Moonshine v2. */
export type JobStatus = 'queued' | 'running' | 'paused' | 'completed' | 'failed' | 'cancelled';
export type JobType = 'generate' | 'train';

export const JOB_TYPE_LABELS: Record<JobType, string> = {
	generate: 'Generate Questions',
	train: 'Train + evaluate'
};

export const STATUS_LABELS: Record<JobStatus, string> = {
	queued: 'Queued',
	running: 'Running',
	paused: 'Paused',
	completed: 'Completed',
	failed: 'Failed',
	cancelled: 'Cancelled'
};

/** Measured on the Mac Studio (Sept 2026): the teacher writes ~2–2.5 s per item. */
export const SECONDS_PER_GENERATED_ITEM = 2.25;
/** Grounded in source documents (a document section in every request): ~7 s per item. */
export const SECONDS_PER_GROUNDED_ITEM = 7;
/**
 * Answer check (the Teacher re-solves every item, plus replacements for dropped ones), as a multiplier range.
 * Calibrated Sept 27 2026 on the Mac Studio: plain AP Calc run 25 kept / 29 checked, generation ~2.35 s + check
 * ~2.5 s per item with a 14% drop rate (~2.4x); grounded FRC manual run 15.4 s per item vs 7 s unchecked (~2.2x).
 */
export const ANSWER_CHECK_OVERHEAD: [number, number] = [2.2, 2.7];

/** Generate Questions answer-check modes (job param CHECK_MODE; scripts/gen_questions.py). Missing = strict. */
export const CHECK_MODES = ['strict', 'quality', 'off'] as const;
export type CheckMode = (typeof CHECK_MODES)[number];
export const CHECK_MODE_LABELS: Record<CheckMode, string> = { strict: 'Strict', quality: 'Quality only', off: 'Off' };
export const CHECK_MODE_HELP: Record<CheckMode, string> = {
	strict: 'One right answer: math, science, facts. The TEACHER re-solves every question and drops any whose answers disagree.',
	quality: 'Coaching, conversation, writing. Checks safety and your rules, allows varied answers.',
	off: 'Fastest, no checking. Only broken lines and repeats are removed.'
};
export const CHECK_MODE_OVERHEAD: Record<CheckMode, [number, number]> = {
	strict: ANSWER_CHECK_OVERHEAD,
	quality: [1.3, 1.5],
	off: [1, 1]
};
export function checkMode(v: unknown): CheckMode {
	return CHECK_MODES.includes(v as CheckMode) ? (v as CheckMode) : 'strict';
}
/**
 * How a Train + evaluate job grades held-out answers (scripts/train_eval.py decide_grading):
 * exact = the Teacher checks the final answer (strict data); rubric = the Teacher grades answer quality 1-5
 * against the reference and the program's rules (quality/off data). Reports without "grading" are exact.
 */
export const GRADING_METHODS = ['exact', 'rubric'] as const;
export type GradingMethod = (typeof GRADING_METHODS)[number];
export const GRADING_LABELS: Record<GradingMethod, string> = {
	exact: 'Final answer correct',
	rubric: 'Answer quality (TEACHER-graded)'
};
export const GRADING_HELP: Record<GradingMethod, string> = {
	exact: 'Exact final-answer grading: an answer counts only if its final answer matches the answer key (right for math, science and facts).',
	rubric: 'TEACHER rubric grading: open-ended answers (coaching, conversation) are scored 1–5 against the reference answer and your PROMPT’s role, scope and rules; 4 or 5 is a pass.'
};
export const GRADING_SOURCE_LABELS: Record<string, string> = {
	param: 'set on the job',
	dataset: 'answer-check mode saved in the uploaded data',
	source_job: 'answer-check mode of the Generate job the data came from',
	auto: 'auto-detected from the answer key',
	default: 'default',
	legacy: 'graded before grading methods existed'
};
export function gradingMethod(v: unknown): GradingMethod {
	const m = (v as { method?: unknown } | null | undefined)?.method ?? v;
	return m === 'rubric' ? 'rubric' : 'exact';
}
/** Default for a PROMPT: its "ANSWER CHECK: strict|quality|off" line (interview meta-prompt), else a heuristic, else strict. */
export function suggestCheckMode(prompt: string): CheckMode {
	const m = /ANSWER\s*CHECK\s*:\s*\**\s*(strict|quality|off)/i.exec(prompt || '');
	if (m) return m[1].toLowerCase() as CheckMode;
	const t = (prompt || '').toLowerCase();
	const open = (t.match(/\b(coach(ing)?|conversation(al)?|role-?play|creative|open-ended|counsel(ing)?|mentor(ing)?|encourag\w*|empath\w*|feedback|brainstorm\w*|journal\w*|essay|story|stories|chat)\b/g) ?? []).length;
	const exact = (t.match(/\b(final answer|multiple choice|exactly one correct|calculate|solve|equation|a\)|b\)|choices a)\b/g) ?? []).length;
	return open >= 2 && open > exact ? 'quality' : 'strict';
}

/**
 * Source-document roles on Generate Questions (scripts/gen_questions.py DOC_WEIGHTS). The Teacher writes each batch
 * from one section of the documents; a section of a main document is picked 3x as often as a supporting one, and a
 * background section about 1/3 as often (and only for facts related to the PROMPT's program).
 */
export const DOC_ROLES = ['main', 'supporting', 'background'] as const;
export type DocRole = (typeof DOC_ROLES)[number];
export const DEFAULT_DOC_ROLE: DocRole = 'supporting';
export const DOC_ROLE_LABELS: Record<DocRole, string> = {
	main: 'Main (used most)',
	supporting: 'Supporting (normal)',
	background: 'Background (used a little)'
};
export function docRole(v: unknown): DocRole {
	return typeof v === 'string' && (DOC_ROLES as readonly string[]).includes(v) ? (v as DocRole) : DEFAULT_DOC_ROLE;
}
