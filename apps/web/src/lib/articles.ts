/** Article provenance labels come from each snapshot's own provider field. */
import type { Article } from "./api";

const providers: Record<Article["source"]["provider"], string> = {
  wikivoyage: "Wikivoyage",
  osm: "OpenStreetMap",
  google_places: "Google Places",
  synthetic: "合成数据",
  rurubu: "るるぶ（向日市）",
};

export const articleMessage = (id: string, question: string) =>
  `请参考攻略 ${id}\n${question}`;

export const providerLabel = (provider: Article["source"]["provider"]) =>
  providers[provider];

export const sourceNames = (articles: readonly Article[]) =>
  [
    ...new Set(
      articles.map((article) => providerLabel(article.source.provider)),
    ),
  ].join("、");
