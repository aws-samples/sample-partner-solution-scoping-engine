import { http, HttpResponse } from 'msw';
import template from '../../../backend/config/config-template.json';
import { api } from './server';

// The classification config the backend ships with, so tests follow changes to the real rules.
export const CLASSIFICATION_CONFIG = template.FILE_CLASSIFICATION_CONFIG;

// Mirrors file_routes.get_assistant_classification_config: unknown personas get the 'default' config.
export function assistantConfigFor(persona) {
  const configs = CLASSIFICATION_CONFIG.assistant_configs;
  return {
    rules: CLASSIFICATION_CONFIG.rules,
    assistant_config: configs[persona] || configs.default || {},
    document_type_mapping: CLASSIFICATION_CONFIG.document_type_mapping
  };
}

export const classificationHandlers = [
  http.get(api('/file-classification/config'), () => HttpResponse.json({ success: true, config: CLASSIFICATION_CONFIG })),
  http.get(api('/file-classification/config/:persona'), ({ params }) => (
    HttpResponse.json({ success: true, config: assistantConfigFor(params.persona) })
  ))
];
