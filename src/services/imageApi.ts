import { getAiAuthorizationHeader } from '../firebase';
import { User } from '../types';

export interface GenerateImageParams {
  prompt: string;
  style?: string;
  aspectRatio?: '16:9' | '1:1' | '4:3' | '3:4' | '9:16';
  user: User;
}

export interface GenerateImageResult {
  success: boolean;
  imageUrl?: string;
  /** false يعني أن الناتج صورة بديلة من مكتبة ثابتة (تعذّر الاتصال
   *  الحقيقي بـ Gemini) — لم يُخصَم أي مبلغ ولم تُستهلَك أي حصة في هذه الحالة. */
  isAiGenerated?: boolean;
  charged?: boolean;
  cost?: number;
  remainingFreeUses?: number;
  newBalance?: number | null;
  error?: string;
  message?: string;
}

export async function requestAiImageGeneration(
  params: GenerateImageParams
): Promise<GenerateImageResult> {
  const { prompt, style = 'oil_painting', aspectRatio = '16:9', user } = params;

  try {
    // The shared helper creates/uses an anonymous Firebase session for
    // visitors and always returns a verified bearer token.
    const authorization = await getAiAuthorizationHeader();
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      Authorization: authorization
    };

    // ملاحظة: لا يُرسَل userId/userEmail بعد الآن — السيرفر يشتق هوية
    // المستخدم من توكن Firebase الحقيقي في الترويسة فقط (verifyRequestAuth)،
    // فلا حاجة ولا معنى لإرسالها من العميل (كانت تُقرأ سابقاً كمصدر موثوق
    // خطأً، ما يسمح بانتحال أي حساب).
    const res = await fetch('/api/ai/generate-image', {
      method: 'POST',
      headers,
      body: JSON.stringify({ prompt, style, aspectRatio })
    });

    const data = await res.json();

    if (!res.ok) {
      return {
        success: false,
        error: data.error || 'generation_failed',
        message: data.message || 'تعذر توليد الصورة.'
      };
    }

    return {
      success: true,
      imageUrl: data.imageUrl,
      isAiGenerated: data.isAiGenerated,
      charged: data.charged,
      cost: data.cost,
      remainingFreeUses: data.remainingFreeUses,
      newBalance: data.newBalance
    };
  } catch (err: any) {
    console.error('requestAiImageGeneration network error:', err);
    return {
      success: false,
      error: 'network_error',
      message: 'تعذر الاتصال بالخادم لتوليد الصورة. يرجى التحقق من اتصالك بالإنترنت.'
    };
  }
}
