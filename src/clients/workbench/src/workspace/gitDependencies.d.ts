declare module 'picomatch/posix' {
  export default function picomatch(patterns: string[]): (path: string) => boolean;
}
