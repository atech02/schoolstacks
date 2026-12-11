import { apiFetch } from '../services/api';

export const SERVER_UPLOAD_THRESHOLD_BYTES = 4 * 1024 * 1024; // 4 MB (below Vercel's 4.5 MB limit)

export function formatFileSize(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export interface ClientUploadPrepResult {
  mode: 'server' | 'client';
  uploaded_blob_url?: string;
  uploaded_file_name?: string;
}

/**
 * Prepares a file upload for Classroom Notes, Study Materials, or Assignments.
 * - Files <= 4 MB use the standard authenticated Flask multipart endpoint.
 * - Files > 4 MB (up to 10/15 MB) request a short-lived, narrowly scoped private
 *   Vercel Blob client token from `/api/storage/client-upload-token` and upload
 *   directly to Vercel Blob with real progress reporting, bypassing Vercel's 4.5 MB
 *   serverless function request-body limit.
 */
export async function preparePrivateFileUpload(
  file: File,
  options: {
    category: 'classroom_notes' | 'materials' | 'assignments' | 'submissions';
    classId?: string | number;
    subjectId?: string | number;
    assignmentId?: string | number;
    maxBytes: number;
    onProgress?: (pct: number) => void;
  }
): Promise<ClientUploadPrepResult> {
  if (file.size === 0) {
    throw new Error('The selected file is empty. Please choose a valid document.');
  }
  if (file.size > options.maxBytes) {
    const limitMb = Math.round(options.maxBytes / (1024 * 1024));
    throw new Error(
      `"${file.name}" (${formatFileSize(file.size)}) exceeds the maximum ${limitMb} MB limit.`
    );
  }

  if (file.size <= SERVER_UPLOAD_THRESHOLD_BYTES) {
    options.onProgress?.(25);
    return { mode: 'server' };
  }

  // Step 1: Request short-lived, scoped private client token from Flask
  options.onProgress?.(5);
  const tokenRes = await apiFetch<{
    client_token: string;
    upload_url: string;
    store_id: string;
    api_version: string;
    access: string;
    content_type: string;
  }>('/api/storage/client-upload-token', {
    method: 'POST',
    body: JSON.stringify({
      category: options.category,
      class_id: options.classId,
      subject_id: options.subjectId,
      assignment_id: options.assignmentId,
      filename: file.name,
      file_size: file.size,
      content_type: file.type || 'application/octet-stream',
    }),
  });

  // Step 2: Upload directly to Private Vercel Blob with real XHR progress tracking
  const blobUrl = await new Promise<string>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', tokenRes.upload_url, true);
    xhr.setRequestHeader('Authorization', `Bearer ${tokenRes.client_token}`);
    xhr.setRequestHeader('x-api-version', tokenRes.api_version || '12');
    xhr.setRequestHeader('x-vercel-blob-access', tokenRes.access || 'private');
    if (tokenRes.store_id) {
      xhr.setRequestHeader('x-vercel-blob-store-id', tokenRes.store_id);
    }
    xhr.setRequestHeader('x-content-type', tokenRes.content_type || 'application/octet-stream');

    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && ev.total > 0) {
        const pct = Math.min(92, Math.max(10, Math.round((ev.loaded / ev.total) * 90)));
        options.onProgress?.(pct);
      }
    };

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          const parsed = JSON.parse(xhr.responseText);
          if (parsed?.url) {
            options.onProgress?.(95);
            resolve(parsed.url);
            return;
          }
        } catch {}
        reject(new Error('Storage returned an unexpected response. Please retry the upload.'));
        return;
      }

      let detail = '';
      try {
        const parsed = JSON.parse(xhr.responseText);
        detail = parsed?.error?.message || parsed?.message || '';
      } catch {}
      if (xhr.status === 413) {
        reject(new Error('File exceeds the maximum allowed upload size.'));
      } else if (xhr.status === 401 || xhr.status === 403) {
        reject(new Error('Upload session expired or denied. Please click Retry to try again.'));
      } else if (detail) {
        reject(new Error(`File upload failed: ${detail}`));
      } else {
        reject(new Error(`File upload could not be completed (HTTP ${xhr.status}). Please retry.`));
      }
    };

    xhr.onerror = () => {
      reject(new Error('Network error while uploading file. Please check your connection and retry.'));
    };

    xhr.send(file);
  });

  return {
    mode: 'client',
    uploaded_blob_url: blobUrl,
    uploaded_file_name: file.name,
  };
}
