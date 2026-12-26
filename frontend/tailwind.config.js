/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{js,jsx}'],
  theme: {
    extend: {
      colors: {
        flame: {
          bg: '#F7F8F3',
          card: '#FFFFFF',
          surface: '#F0F4EA',
          accent: '#6F9F63',
          accentHover: '#5B8850',
          highlight: '#DCECC4',
          text: '#202820',
          muted: '#667166',
          border: '#E3E9DF',
        },
      },
      fontFamily: {
        sans: ['Inter', 'system-ui', '-apple-system', 'Segoe UI', 'Roboto', 'sans-serif'],
        mono: ['JetBrains Mono', 'ui-monospace', 'SFMono-Regular', 'Menlo', 'monospace'],
      },
    },
  },
  plugins: [],
};
