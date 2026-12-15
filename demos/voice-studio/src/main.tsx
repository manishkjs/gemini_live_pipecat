import { createRoot } from "react-dom/client";
import "./globals.css";
import { GlassStyles } from "./components/liquid-glass";
import { StudioErrorBoundary } from "./components/studio/error-boundary";
import VoiceStudio from "./components/voice-studio";

const rootElement = document.getElementById("root");
if (!rootElement) {
  throw new Error("Missing #root mount element");
}
createRoot(rootElement).render(
  <StudioErrorBoundary>
    <GlassStyles />
    <VoiceStudio />
  </StudioErrorBoundary>,
);
