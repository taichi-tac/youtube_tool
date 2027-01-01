"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { supabase } from "@/lib/supabase";

/** Supabase Auth の英語エラーを利用者向けの日本語に変換する */
function toJapaneseAuthError(message: string): string {
  const m = message.toLowerCase();
  if (m.includes("invalid login credentials")) {
    return "メールアドレスまたはパスワードが正しくありません。日本語入力（全角）がオフになっているか、入力ミスがないかご確認ください。";
  }
  if (m.includes("user already registered") || m.includes("already been registered")) {
    return "このメールアドレスはすでに登録されています。下の「ログイン」からログインしてください。";
  }
  if (m.includes("email not confirmed")) {
    return "メールアドレスの確認が完了していません。届いた確認メールのリンクを開いてください。";
  }
  if (m.includes("password should be at least") || m.includes("weak password")) {
    return "パスワードが短すぎるか、簡単すぎます。6文字以上で、推測されにくいパスワードを設定してください。";
  }
  if (m.includes("invalid email") || m.includes("unable to validate email") || (m.includes("email address") && m.includes("invalid"))) {
    return "メールアドレスの形式が正しくありません。";
  }
  if (m.includes("rate limit") || m.includes("too many requests") || m.includes("for security purposes")) {
    return "短時間に操作が集中したため、一時的に制限されています。しばらく待ってからもう一度お試しください。";
  }
  if (m.includes("signups not allowed") || m.includes("signup is disabled")) {
    return "現在、新規登録を受け付けていません。";
  }
  if (m.includes("user is banned")) {
    return "このアカウントは現在ご利用いただけません。管理者にお問い合わせください。";
  }
  if (m.includes("failed to fetch") || m.includes("network")) {
    return "通信に失敗しました。インターネット接続を確認して、もう一度お試しください。";
  }
  return `エラーが発生しました（${message}）`;
}

export default function LoginPage() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [isSignUp, setIsSignUp] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    setError(null);
    setMessage(null);

    try {
      if (isSignUp) {
        const { data: signUpData, error: signUpError } = await supabase.auth.signUp({
          email,
          password,
          options: {
            emailRedirectTo: `${window.location.origin}/`,
          },
        });
        if (signUpError) {
          setError(toJapaneseAuthError(signUpError.message));
        } else if (signUpData.session) {
          // メール確認が不要な設定（自動確認）では登録と同時にログイン済みになるため、
          // そのままダッシュボードへ遷移する
          router.push("/");
        } else {
          setMessage(
            "アカウントを作成しました。確認メールをご確認ください。"
          );
        }
      } else {
        const { error: signInError } = await supabase.auth.signInWithPassword({
          email,
          password,
        });
        if (signInError) {
          setError(toJapaneseAuthError(signInError.message));
        } else {
          router.push("/");
        }
      }
    } catch (err) {
      setError("予期せぬエラーが発生しました");
      console.error(err);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="rounded-lg border border-gray-200 bg-white p-8 shadow-sm">
      <div className="mb-6 text-center">
        <h1 className="text-2xl font-bold text-gray-900">
          {isSignUp ? "アカウント作成" : "ログイン"}
        </h1>
        <p className="mt-1 text-sm text-gray-500">YouTube Toolにログイン</p>
      </div>

      {error && (
        <div className="mb-4 rounded-lg bg-red-50 p-3 text-sm text-red-700">
          {error}
        </div>
      )}

      {message && (
        <div className="mb-4 rounded-lg bg-green-50 p-3 text-sm text-green-700">
          {message}
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label className="mb-1 block text-sm font-medium text-gray-700">
            メールアドレス
          </label>
          <input
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="you@example.com"
            className="w-full rounded-lg border border-gray-300 px-4 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
            required
            disabled={loading}
          />
        </div>
        <div>
          <label className="mb-1 block text-sm font-medium text-gray-700">
            パスワード
          </label>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="パスワードを入力"
            className="w-full rounded-lg border border-gray-300 px-4 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
            required
            disabled={loading}
            minLength={6}
          />
        </div>
        <button
          type="submit"
          disabled={loading}
          className="w-full rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {loading
            ? "処理中..."
            : isSignUp
              ? "アカウント作成"
              : "ログイン"}
        </button>
      </form>

      <div className="mt-4 text-center">
        <button
          type="button"
          onClick={() => {
            setIsSignUp(!isSignUp);
            setError(null);
            setMessage(null);
          }}
          className="text-sm text-blue-600 hover:text-blue-700"
        >
          {isSignUp
            ? "既にアカウントをお持ちですか? ログイン"
            : "アカウントをお持ちでないですか? 新規登録"}
        </button>
      </div>
    </div>
  );
}
