import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { act, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FileClassificationUtils } from '../services/fileService';
import { classificationHandlers } from '../test/classification';
import { server } from '../test/server';
import FileClassificationModal from './FileClassificationModal';

const POC = 'apn_funding_assistant';
const FILES = [
  { name: 'Acme SOW.docx', size: 20480 },
  { name: 'whiteboard.jpg', size: 512000 },
  { name: 'notes.txt', size: 100 }
];

let options;
beforeEach(async () => {
  vi.spyOn(console, 'log').mockImplementation(() => {});
  server.use(...classificationHandlers);
  options = await FileClassificationUtils.getSelectOptions(POC);
});
afterEach(() => FileClassificationUtils.clearCache());

// Holds the classification state the way ChatToolbar does and passes the same props.
function Harness({ validationResult = { valid: true, missing: [] }, autoClassifications = {}, persona = POC, ...props }) {
  const [classifications, setClassifications] = useState({});
  return (
    <FileClassificationModal
      isVisible
      selectedFiles={FILES}
      fileClassifications={classifications}
      onFileClassification={(name, type) => {
        props.onFileClassification?.(name, type);
        setClassifications((prev) => ({ ...prev, [name]: type }));
      }}
      autoClassifications={autoClassifications}
      classificationOptions={options}
      validationResult={validationResult}
      assistantPersona={persona}
      getFileClassification={(name) => options.find((o) => o.value === (classifications[name] ?? '')) || null}
      getSelectOptions={() => options}
      onClose={props.onClose ?? vi.fn()}
      onContinue={props.onContinue ?? vi.fn()}
    />
  );
}

const modal = () => within(screen.getByRole('dialog'));
const summary = () => screen.getByText('Summary:').parentElement.parentElement.textContent;

describe('FileClassificationModal', () => {
  it('lists the files with sizes and marks auto-detected ones', () => {
    render(<Harness autoClassifications={{ 'Acme SOW.docx': 'sow_document' }} />);

    expect(modal().getByText('Files to Classify')).toBeInTheDocument();
    const sowRow = modal().getByText('Acme SOW.docx').closest('tr');
    expect(within(sowRow).getByText('20 KB')).toBeInTheDocument();
    expect(within(sowRow).getByText('• Auto-detected')).toBeInTheDocument();
    expect(within(modal().getByText('notes.txt').closest('tr')).queryByText('• Auto-detected')).not.toBeInTheDocument();
  });

  it('shows the POC funding requirements only to the POC funding assistant', () => {
    const { unmount } = render(<Harness />);
    expect(modal().getByText('POC Funding Requirements:')).toBeInTheDocument();
    unmount();

    render(<Harness persona="aws_solutions_assistant" />);
    expect(modal().queryByText('POC Funding Requirements:')).not.toBeInTheDocument();
  });

  it('blocks Continue and names the missing types', () => {
    render(<Harness validationResult={{ valid: false, missing: ['architecture_diagram'] }} />);

    expect(modal().getByRole('button', { name: 'Missing Required Files (1)' })).toBeDisabled();
    expect(modal().getByText('Missing Required Files')).toBeInTheDocument();
    expect(modal().getByText('Architecture Diagram (Required)', { selector: 'strong' })).toBeInTheDocument();
  });

  it('continues or cancels', async () => {
    const onContinue = vi.fn();
    const onClose = vi.fn();
    render(<Harness onContinue={onContinue} onClose={onClose} />);

    await userEvent.click(modal().getByRole('button', { name: 'Continue with Classifications' }));
    await userEvent.click(modal().getByRole('button', { name: 'Cancel' }));

    expect(onContinue).toHaveBeenCalledOnce();
    expect(onClose).toHaveBeenCalledOnce();
  });

  it('records the chosen type and updates the summary', () => {
    const onFileClassification = vi.fn();
    render(<Harness autoClassifications={{ 'Acme SOW.docx': 'sow_document' }} onFileClassification={onFileClassification} />);
    expect(summary()).toBe('Summary:SOW Document (Auto): 1Unclassified: 2');

    const select = createWrapper(document.body).findTable().findBodyCell(2, 2).findSelect();
    act(() => select.openDropdown());
    act(() => select.selectOptionByValue('architecture_diagram', { expandToViewport: true }));

    expect(onFileClassification).toHaveBeenCalledWith('whiteboard.jpg', 'architecture_diagram');
    expect(select.findTrigger().getElement()).toHaveTextContent('Architecture Diagram (Required)');
    expect(summary()).toBe('Summary:SOW Document (Auto): 1Architecture Diagram: 1Unclassified: 1');
  });
});
