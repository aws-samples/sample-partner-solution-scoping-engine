import { http, HttpResponse } from 'msw';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { classificationHandlers } from '../test/classification';
import { api, record, server } from '../test/server';
import {
  FileClassificationUtils,
  fileClassificationService,
  getDocumentCFSignedUrl,
  getDocumentS3SignedUrl,
  isExtensionAllowed,
  validateFileExtensions
} from './fileService';

const POC = 'apn_funding_assistant';
const SOLUTIONS = 'aws_solutions_assistant';
const files = (...names) => names.map((name) => ({ name }));

beforeEach(() => {
  vi.spyOn(console, 'log').mockImplementation(() => {});
  vi.spyOn(console, 'debug').mockImplementation(() => {});
  vi.spyOn(console, 'error').mockImplementation(() => {});
  server.use(...classificationHandlers);
});

afterEach(() => {
  FileClassificationUtils.clearCache();
  vi.useRealTimers();
});

describe('fileClassificationService', () => {
  it('caches the config for five minutes', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    const calls = record();
    server.use(http.get(api('/file-classification/config'), calls.handler(() => HttpResponse.json({ success: true, config: { rules: {} } }))));

    await fileClassificationService.getClassificationConfig();
    vi.advanceTimersByTime(4 * 60 * 1000);
    await fileClassificationService.getClassificationConfig();
    expect(calls.requests).toHaveLength(1);

    vi.advanceTimersByTime(60 * 1000);
    await fileClassificationService.getClassificationConfig();
    expect(calls.requests).toHaveLength(2);
  });

  it.each([
    ['an HTTP error', () => new HttpResponse(null, { status: 500 })],
    ['success: false', () => HttpResponse.json({ success: false, error: 'not found' })]
  ])('turns %s into a friendly message', async (_label, resolver) => {
    server.use(http.get(api('/file-classification/config/:persona'), resolver));

    await expect(fileClassificationService.getAssistantConfig(POC))
      .rejects.toThrow(`Unable to load configuration for ${POC}. Please check your connection and try again.`);
  });
});

describe('classifyFile', () => {
  it.each([
    ['Acme SOW v2.docx', 'sow_document', 'high', 'keyword'],
    ['aws_poc.key', 'sow_document', 'high', 'priority_keyword'],
    ['NETWORK-TOPOLOGY.PNG', 'architecture_diagram', 'high', 'keyword'],
    ['estimate.csv', 'pricing_calculator_csv', 'medium', 'extension'],
    // Several rules accept .pdf; the lowest priority number wins.
    ['scan_0042.pdf', 'sow_document', 'medium', 'extension'],
    ['q3.pptx', 'presentation', 'medium', 'extension']
  ])('%s is %s (%s, by %s)', async (name, type, confidence, method) => {
    expect(await FileClassificationUtils.classifyFile(name)).toEqual({ type, confidence, method });
  });

  it('never picks "other" automatically', async () => {
    expect(await FileClassificationUtils.classifyFile('archive.zip')).toEqual({ type: null, confidence: 'none', method: 'none' });
  });

  describe('with custom rules', () => {
    const useRules = (rules) => server.use(http.get(api('/file-classification/config'), () => (
      HttpResponse.json({ success: true, config: { rules } })
    )));

    it('skips "other" even when its keywords match', async () => {
      useRules({ other: { keywords: ['misc'] } });
      expect((await FileClassificationUtils.classifyFile('misc.pdf')).type).toBeNull();
    });

    it('breaks ties by priority, not by rule order', async () => {
      useRules({ contract: { extensions: ['.pdf'], priority: 4 }, sow_document: { extensions: ['.pdf'], priority: 1 } });
      expect((await FileClassificationUtils.classifyFile('scan.pdf')).type).toBe('sow_document');
    });
  });

  it('reports an error when the rules cannot be loaded', async () => {
    server.use(http.get(api('/file-classification/config'), () => HttpResponse.error()));

    expect(await FileClassificationUtils.classifyFile('Acme SOW.docx')).toEqual({ type: null, confidence: 'none', method: 'error' });
  });
});

describe('validateFilesNeedClassification', () => {
  it.each([
    ['clear SOW and diagram', ['Acme SOW.docx', 'architecture.png'], false],
    ['no match at all', ['archive.zip'], true],
    ['a required type matched only by extension', ['scan_0042.pdf'], true],
    ['an optional type matched only by extension', ['estimate.csv'], false]
  ])('POC funding with %s: %s', async (_label, names, expected) => {
    expect(await FileClassificationUtils.validateFilesNeedClassification(files(...names), POC)).toBe(expected);
  });

  it('never asks when the assistant hides the modal or has classification off', async () => {
    expect(await FileClassificationUtils.validateFilesNeedClassification(files('archive.zip'), SOLUTIONS)).toBe(false);
    expect(await FileClassificationUtils.validateFilesNeedClassification(files('archive.zip'), 'unknown_persona')).toBe(false);
  });
});

describe('validateRequiredFiles', () => {
  it('is valid when confident matches cover every required type', async () => {
    const result = await FileClassificationUtils.validateRequiredFiles(files('Acme SOW.docx', 'architecture.png'), {}, POC);

    expect(result).toMatchObject({ valid: true, missing: [], required: ['sow_document', 'architecture_diagram'] });
  });

  it('lists the missing required types', async () => {
    const result = await FileClassificationUtils.validateRequiredFiles(files('Acme SOW.docx'), {}, POC);

    expect(result).toMatchObject({ valid: false, missing: ['architecture_diagram'] });
  });

  it('counts types the user picked', async () => {
    const result = await FileClassificationUtils.validateRequiredFiles(
      files('Acme SOW.docx', 'whiteboard.png'), { 'whiteboard.png': 'architecture_diagram' }, POC);

    expect(result.valid).toBe(true);
  });

  it('does not count extension-only matches', async () => {
    const result = await FileClassificationUtils.validateRequiredFiles(files('scan_0042.pdf', 'architecture.png'), {}, POC);

    expect(result.missing).toEqual(['sow_document']);
  });

  it('is always valid when classification is off for the assistant', async () => {
    expect(await FileClassificationUtils.validateRequiredFiles([], {}, 'unknown_persona')).toEqual({ valid: true, missing: [] });
  });
});

describe('select options and auto classifications', () => {
  it('offers auto-detect, then required, optional and other types', async () => {
    const options = await FileClassificationUtils.getSelectOptions(POC);

    expect(options.map((o) => [o.value, o.label, o.tags])).toEqual([
      ['', 'Auto-detect', []],
      ['sow_document', 'SOW Document (Required)', ['Required']],
      ['architecture_diagram', 'Architecture Diagram (Required)', ['Required']],
      ['pricing_calculator_csv', 'Pricing Calculator', []],
      ['funding_document', 'Funding Document', []],
      ['other', 'Other Document', []]
    ]);
  });

  it('falls back to auto-detect only when the config cannot be loaded', async () => {
    server.use(http.get(api('/file-classification/config/:persona'), () => HttpResponse.error()));

    expect(await FileClassificationUtils.getSelectOptions(POC)).toEqual([
      { value: '', label: 'Auto-detect', description: 'Let the system automatically detect the file type', tags: [] }
    ]);
  });

  it('pre-fills high and medium confidence matches', async () => {
    const result = await FileClassificationUtils.getAutoClassifications(files('Acme SOW.docx', 'estimate.csv', 'archive.zip'), POC);

    expect(result).toEqual({ 'Acme SOW.docx': 'sow_document', 'estimate.csv': 'pricing_calculator_csv' });
  });
});

describe('allowed extensions', () => {
  it('accepts allowed extensions in any case and explains rejections', async () => {
    const result = await validateFileExtensions(files('Report.PDF', 'setup.exe'));

    expect(result.valid).toBe(false);
    expect(result.validFiles.map((f) => f.name)).toEqual(['Report.PDF']);
    expect(result.invalidFiles[0].reason).toMatch(/^Extension \.exe not allowed\. Allowed: txt, csv, json, pdf/);
  });

  it('checks a single extension with or without the dot', async () => {
    expect(await isExtensionAllowed('.PDF')).toBe(true);
    expect(await isExtensionAllowed('exe')).toBe(false);
  });
});

describe('signed URLs', () => {
  it('asks for a CloudFront URL with the version and a cache buster', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(1_700_000_000_000);
    const calls = record();
    server.use(http.get(api('/chats/c1/documents/cf_signedurl/*'), calls.handler(() => HttpResponse.json({ url: 'https://cdn/x' }))));

    expect(await getDocumentCFSignedUrl('c1', 'pricing/estimate.csv', 'v9')).toEqual({ url: 'https://cdn/x' });

    const { url } = calls.requests[0];
    expect(url.pathname).toBe('/api/chats/c1/documents/cf_signedurl/pricing/estimate.csv');
    expect(Object.fromEntries(url.searchParams)).toEqual({ version_id: 'v9', _t: '1700000000000' });
  });

  it('asks for an S3 URL for diagrams', async () => {
    const calls = record();
    server.use(http.get(api('/chats/c1/documents/diagram/s3_signedurl/:name'), calls.handler(() => HttpResponse.json({ url: 'u' }))));

    await getDocumentS3SignedUrl('c1', 'arch.png');

    expect(calls.requests[0].url.pathname).toBe('/api/chats/c1/documents/diagram/s3_signedurl/arch.png');
  });
});
