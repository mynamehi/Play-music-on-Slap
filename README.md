# Play music on Slap

スラップ音をきっかけに、Spotify のお気に入り曲をランダム再生する個人制作のプロトタイプです。

## Agenda

- [前提環境](#前提環境)
- [環境構築](#環境構築)
- [実行方法](#実行方法)
- [注意事項](#注意事項)

## 前提環境

- Python 3.x
- `sounddevice`
- マイク入力が使える PC
- Spotify デスクトップアプリ
- Spotify Premium アカウント
- Spotify Developer Dashboard で発行した `Client ID`

## 環境構築

1. Python 環境を用意します。
2. 必要パッケージをインストールします。

```powershell
pip install sounddevice
```

3. `local_config.example.json` をコピーして `local_config.json` を作成します。
4. `local_config.json` の `spotify.client_id` に、自分の Spotify アプリの `Client ID` を設定します。
5. Spotify Developer Dashboard 側で Redirect URI に `http://127.0.0.1:8787/callback` を追加します。

## 実行方法

```powershell
python test.py
```

初回実行時はブラウザで Spotify 認証が開きます。認証後、トークン情報はローカルにキャッシュされます。

## 注意事項

- `local_config.json` と `.spotify_token_cache.json` は公開しないでください。
- 本リポジトリの内容は、作者の個人制作物です。
- 作者の許可なく、コードや構成のコピー、転載、再配布を禁止します。
- 個人の趣味の範囲で参考にすることは問題ありません。
- SNS、動画、配信、記事、コミュニティ投稿等で、本プロジェクトの内容を無断で利用・転載・紹介することは禁止します。
